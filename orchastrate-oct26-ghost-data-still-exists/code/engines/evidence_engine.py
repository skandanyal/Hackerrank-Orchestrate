"""
Evidence Extraction & Parsing Engine for Ghost Data Still Exists.
Discovers, indexes, and inspects multi-modal evidence up to the audit_at timestamp:
  - SQLite in-memory databases with schema reflection
  - JSON service exports and snapshot bundles
  - Trace-correlated distributed service logs
  - Plaintext handover files
  - PDF documents
"""

import csv
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from typing import Any, Dict, List, Optional, Set


VISION_USAGE: Dict[str, Any] = {
    'model': None,
    'calls': 0,
    'cache_hits': 0,
    'input_tokens': 0,
    'output_tokens': 0,
}

_GEMINI_CLIENT = None


def _load_gemini_config() -> Dict[str, Any]:
    """Loads Gemini settings from os.environ and repo-root .env without logging secrets."""
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    env_path = os.path.join(repo_root, '.env')
    dotenv_vals: Dict[str, str] = {}
    if os.path.exists(env_path):
        with open(env_path, mode='r', encoding='utf-8') as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith('#') or '=' not in s:
                    continue
                k, v = s.split('=', 1)
                dotenv_vals[k.strip()] = v.strip().strip('"').strip("'")

    def get_cfg(key: str, default: str = '') -> str:
        return (os.environ.get(key) or dotenv_vals.get(key) or default).strip().strip('"').strip("'")

    temp_str = get_cfg('GEMINI_TEMPERATURE', '0')
    try:
        temperature = float(temp_str)
    except ValueError:
        temperature = 0.0

    return {
        'model': get_cfg('GEMINI_MODEL', 'gemini-4-hydrogen'),
        'api_key': get_cfg('GEMINI_API_KEY', ''),
        'thinking_level': get_cfg('GEMINI_THINKING_LEVEL', 'medium').lower(),
        'temperature': temperature,
    }


def _extract_image_facts(fpath: str) -> List[Dict[str, Any]]:
    """Extracts structured deletion-audit facts from an image using SHA-256 disk cache + Gemini Vision."""
    global _GEMINI_CLIENT
    try:
        with open(fpath, mode='rb') as f:
            img_bytes = f.read()
    except Exception:
        return []

    sha256 = hashlib.sha256(img_bytes).hexdigest()
    cache_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'cache'))
    os.makedirs(cache_dir, exist_ok=True)
    cache_path = os.path.join(cache_dir, f'vision_{sha256}.json')

    if os.path.exists(cache_path):
        try:
            with open(cache_path, mode='r', encoding='utf-8') as cf:
                cached = json.load(cf)
            VISION_USAGE['cache_hits'] += 1
            if not VISION_USAGE['model'] and cached.get('model'):
                VISION_USAGE['model'] = cached.get('model')
            return cached.get('records', [])
        except Exception:
            pass

    cfg = _load_gemini_config()
    if not cfg['api_key']:
        return []

    VISION_USAGE['model'] = cfg['model']

    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return []

    if _GEMINI_CLIENT is None:
        _GEMINI_CLIENT = genai.Client(api_key=cfg['api_key'], http_options={'timeout': 15000})

    ext = os.path.splitext(fpath)[1].lower()
    mime_map = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}
    mime_type = mime_map.get(ext, 'image/png')

    prompt = (
        "Inspect this internal admin/console screenshot for a GDPR deletion audit. "
        "Extract EVERY visible user/system record as a JSON object with a single key \"records\", "
        "where each element has: "
        "\"emails\" (list of lowercase email strings visible for that record), "
        "\"user_ids\" (list of user_id strings like \"user_12\" if visible), "
        "\"system_id\" (one of: account_service, search_service, analytics_platform, support_platform, "
        "integration_service, backup_service, export_service, marketing_platform, object_storage, security_service, identity_service), "
        "\"resource_id\" (exact resource identifier like account_001, search_123, backup_456, support_789, data_flow_111, object_19, marketing_001, export_123, audit_record_123, tombstone_17), "
        "\"state\" (exactly one of: PRESENT, ABSENT, REDACTED, ANONYMIZED, ACTIVE, BLOCKED), "
        "\"notes\" (brief factual summary of visible PII or status)."
    )

    config = types.GenerateContentConfig(
        temperature=cfg['temperature'],
        response_mime_type='application/json',
        thinking_config=types.ThinkingConfig(thinking_level=cfg['thinking_level']),
    )

    last_err = None
    for attempt in range(3):
        try:
            resp = _GEMINI_CLIENT.models.generate_content(
                model=cfg['model'],
                contents=[
                    types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
                    prompt,
                ],
                config=config,
            )
            VISION_USAGE['calls'] += 1
            um = getattr(resp, 'usage_metadata', None)
            in_tok = int(getattr(um, 'prompt_token_count', 0) or 0)
            out_tok = int(getattr(um, 'candidates_token_count', 0) or 0)
            VISION_USAGE['input_tokens'] += in_tok
            VISION_USAGE['output_tokens'] += out_tok

            parsed = json.loads(resp.text or '{}')
            recs = parsed.get('records', []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
            with open(cache_path, mode='w', encoding='utf-8') as cf:
                json.dump({'model': cfg['model'], 'usage': {'input_tokens': in_tok, 'output_tokens': out_tok}, 'records': recs}, cf, indent=2)
            return recs
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            if '429' in err_str or 'rate' in err_str or 'timeout' in err_str or 'unavailable' in err_str or '503' in err_str:
                time.sleep(1.0 * (2 ** attempt))
                continue
            break

    return []


class EvidenceIndex:
    """Indexes evidence files manifest with parsed timestamps and temporal filtering."""
    def __init__(self, dataset_dir: str):
        self.dataset_dir = dataset_dir
        self.manifest_path = os.path.join(dataset_dir, 'evidence_files.csv')
        self.manifest_rows: List[Dict[str, Any]] = []
        self._load_manifest()

    def _load_manifest(self):
        if not os.path.exists(self.manifest_path):
            return
        with open(self.manifest_path, mode='r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for r in reader:
                self.manifest_rows.append({
                    'file_id': r['file_id'],
                    'file_path': r['file_path'],
                    'origin': r['origin'],
                    'captured_at': r['captured_at'],
                })

    def get_candidate_files(self, audit_at: str) -> List[Dict[str, Any]]:
        """Returns evidence captured strictly at or before audit_at cutoff."""
        valid = [r for r in self.manifest_rows if r['captured_at'] <= audit_at]
        valid.sort(key=lambda x: x['captured_at'], reverse=True)
        return valid


class EvidenceParser:
    """Multi-modal evidence file parser extracting user records and resource state."""
    
    @staticmethod
    def parse_file(eid: str, fpath: str, origin: str, user_profile: Dict[str, Any]) -> List[Dict[str, Any]]:
        uid = user_profile['user_id']
        emails = user_profile['emails']
        hashes = user_profile.get('hashes', set())
        resource_ids = user_profile.get('resource_ids', set())
        phones = user_profile.get('phones', set())
        records: List[Dict[str, Any]] = []

        try:
            # Format 1: Text handover
            if fpath.endswith('.txt'):
                with open(fpath, mode='r', encoding='utf-8') as fp:
                    for line in fp:
                        if not line.strip().startswith('-'):
                            continue
                        parts = [p.strip() for p in line.strip().lstrip('-').split('|')]
                        if len(parts) >= 6:
                            ts, sys_id, res_id, category, st, ident = parts[:6]
                            if ident.lower() in emails or (uid and ident == uid) or ident.lower() in hashes:
                                if category == 'USER_PROFILE':
                                    records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'ACCOUNT_PROFILE', 'state': 'ABSENT' if st == 'NOT_FOUND' else 'PRESENT', 'evidence_id': eid})
                                elif category == 'SEARCH_INDEX_ENTRY':
                                    if st == 'FOUND':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                                elif category == 'ANALYTICS_PROFILE':
                                    if st == 'IDENTIFIABLE':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                    elif st == 'ANONYMIZED':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_ANONYMIZED', 'state': 'ANONYMIZED', 'evidence_id': eid})
                                elif category == 'DATA_FLOW':
                                    if st == 'ACTIVE':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'ACTIVE_DATA_FLOW', 'state': 'ACTIVE', 'evidence_id': eid})
                                    elif st == 'DISABLED':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_DISABLED', 'state': 'DISABLED', 'evidence_id': eid})
                                elif category == 'BACKUP_ARCHIVE':
                                    if st == 'ACTIVE':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'RESTORE_RISK', 'state': 'ACTIVE', 'evidence_id': eid})
                                    elif st == 'BLOCKED':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_BLOCKED', 'state': 'BLOCKED', 'evidence_id': eid})
                                elif category == 'SECURITY_AUDIT_LOG':
                                    records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                                elif category == 'SUPPORT_MESSAGE':
                                    if st == 'IDENTIFIABLE':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                    elif st == 'REDACTED':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_REDACTED', 'state': 'REDACTED', 'evidence_id': eid})
                                elif category == 'SUPPORT_ATTACHMENT':
                                    if st == 'FOUND':
                                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})

            # Format 2: JSON bundles & reports
            elif fpath.endswith('.json'):
                with open(fpath, mode='r', encoding='utf-8') as fp:
                    data = json.load(fp)

                if 'service_exports' in data:
                    se = data['service_exports']
                    # account_service
                    for item in se.get('account_service', {}).get('profile_lookups', []):
                        prof = item.get('profile') or {}
                        if (
                            item.get('lookup_key') in emails
                            or item.get('resource_id') == user_profile.get('user_id')
                            or prof.get('email') in emails
                            or (uid and prof.get('customer_reference') == uid)
                        ):
                            records.append({'system_id': 'account_service', 'resource_id': item['resource_id'], 'type': 'ACCOUNT_PROFILE', 'state': 'ABSENT' if item.get('status_code') == 404 else 'PRESENT', 'evidence_id': eid})
                    # search_service
                    for item in se.get('search_service', {}).get('index_queries', []):
                        if item.get('query') in emails:
                            hits = item.get('hits', {})
                            if hits.get('total', 0) > 0:
                                records.append({'system_id': 'search_service', 'resource_id': item['resource_id'], 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                            else:
                                records.append({'system_id': 'search_service', 'resource_id': item['resource_id'], 'type': 'COMPLIANT_ABSENT', 'state': 'ABSENT', 'evidence_id': eid})
                    # analytics_platform
                    for item in se.get('analytics_platform', {}).get('profiles', []):
                        if item.get('email') in emails or (uid and item.get('customer_reference') == uid) or item.get('resource_id') in resource_ids:
                            if item.get('email') or item.get('phone'):
                                records.append({'system_id': 'analytics_platform', 'resource_id': item['resource_id'], 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                            else:
                                records.append({'system_id': 'analytics_platform', 'resource_id': item['resource_id'], 'type': 'COMPLIANT_ANONYMIZED', 'state': 'ANONYMIZED', 'evidence_id': eid})
                    # support_platform
                    for item in se.get('support_platform', {}).get('tickets', []):
                        if item.get('requester_email') in emails or (uid and item.get('customer_reference') == uid):
                            if item.get('requester_email') or item.get('requester_phone'):
                                records.append({'system_id': 'support_platform', 'resource_id': item['resource_id'], 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                            else:
                                records.append({'system_id': 'support_platform', 'resource_id': item['resource_id'], 'type': 'COMPLIANT_REDACTED', 'state': 'REDACTED', 'evidence_id': eid})
                    # integration_service
                    for item in se.get('integration_service', {}).get('connectors', []):
                        if item.get('customer_email') in emails or (uid and item.get('customer_reference') == uid):
                            if item.get('enabled') is True or item.get('enabled') == 1:
                                records.append({'system_id': 'integration_service', 'resource_id': item['resource_id'], 'type': 'ACTIVE_DATA_FLOW', 'state': 'ACTIVE', 'evidence_id': eid})
                            else:
                                records.append({'system_id': 'integration_service', 'resource_id': item['resource_id'], 'type': 'COMPLIANT_DISABLED', 'state': 'DISABLED', 'evidence_id': eid})
                    # backup_service
                    for item in se.get('backup_service', {}).get('restore_entries', []):
                        if item.get('customer_email') in emails or (uid and item.get('customer_reference') == uid):
                            if item.get('restore_allowed') is True or item.get('restore_allowed') == 1:
                                records.append({'system_id': 'backup_service', 'resource_id': item['resource_id'], 'type': 'RESTORE_RISK', 'state': 'ACTIVE', 'evidence_id': eid})
                            else:
                                records.append({'system_id': 'backup_service', 'resource_id': item['resource_id'], 'type': 'COMPLIANT_BLOCKED', 'state': 'BLOCKED', 'evidence_id': eid})
                    # security_service
                    for item in se.get('security_service', {}).get('audit_records', []):
                        if item.get('subject_reference') == uid or any(em in json.dumps(item) for em in emails):
                            records.append({'system_id': 'security_service', 'resource_id': item['resource_id'], 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                    # export_service
                    for item in se.get('export_service', {}).get('exports', []):
                        if item.get('owner_email') in emails or (uid and item.get('customer_reference') == uid):
                            records.append({'system_id': 'export_service', 'resource_id': item['resource_id'], 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})

                elif 'snapshots' in data:
                    for snap in data['snapshots']:
                        dstore = snap.get('data_store')
                        for rec in snap.get('records', []):
                            rec_str = json.dumps(rec)
                            if any(em in rec_str for em in emails) or (uid and uid in rec_str):
                                res_id = rec.get('resource_id')
                                if dstore == 'security_service':
                                    records.append({'system_id': 'security_service', 'resource_id': res_id, 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                                elif dstore == 'identity_service':
                                    if rec.get('name') or rec.get('email') or rec.get('phone'):
                                        records.append({'system_id': 'identity_service', 'resource_id': res_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                    else:
                                        records.append({'system_id': 'identity_service', 'resource_id': res_id, 'type': 'COMPLIANT_REDACTED', 'state': 'REDACTED', 'evidence_id': eid})
                                elif dstore == 'account_service':
                                    records.append({'system_id': 'account_service', 'resource_id': res_id, 'type': 'ACCOUNT_PROFILE', 'state': 'PRESENT', 'evidence_id': eid})

                elif 'customer_export_jobs' in str(data):
                    for rec in data.get('records', []):
                        if rec.get('owner_email') in emails:
                            records.append({'system_id': 'export_service', 'resource_id': rec['resource_id'], 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})

                elif 'customer_analytics' in str(data):
                    for rec in data.get('records', []):
                        if rec.get('email') in emails or (uid and rec.get('customer_reference') == uid) or rec.get('resource_id') in resource_ids:
                            if rec.get('email') or rec.get('phone'):
                                records.append({'system_id': 'analytics_platform', 'resource_id': rec['resource_id'], 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                            else:
                                records.append({'system_id': 'analytics_platform', 'resource_id': rec['resource_id'], 'type': 'COMPLIANT_ANONYMIZED', 'state': 'ANONYMIZED', 'evidence_id': eid})

            # Format 3: SQL databases
            elif fpath.endswith('.sql'):
                conn = sqlite3.connect(':memory:')
                with open(fpath, mode='r', encoding='utf-8') as fp:
                    conn.executescript(fp.read())
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = [r[0] for r in cursor.fetchall() if r[0] != 'snapshot_scope']

                for tbl in tables:
                    cursor.execute(f"PRAGMA table_info(\"{tbl}\")")
                    cols = [c[1] for c in cursor.fetchall()]
                    cursor.execute(f"SELECT * FROM \"{tbl}\"")
                    rows = cursor.fetchall()
                    for row in rows:
                        row_dict = dict(zip(cols, row))
                        row_str = json.dumps(row_dict).lower()
                        
                        # Handle tables with embedded JSON records (customer_data_read_replica / primary)
                        for json_col in ['record_json', 'payload_json']:
                            if json_col in row_dict and row_dict[json_col]:
                                try:
                                    payload = json.loads(row_dict[json_col])
                                    p_str = json.dumps(payload).lower()
                                    if any(em in p_str for em in emails) or (uid and uid.lower() in p_str):
                                        orig = row_dict.get('origin_system', '')
                                        p_res = payload.get('resource_id', row_dict.get('resource_id'))
                                        if orig == 'account_service':
                                            st = 'PRESENT' if payload.get('account_status') == 'ACTIVE' else 'ABSENT'
                                            records.append({'system_id': 'account_service', 'resource_id': p_res, 'type': 'ACCOUNT_PROFILE', 'state': st, 'evidence_id': eid})
                                        elif orig == 'search_service':
                                            records.append({'system_id': 'search_service', 'resource_id': p_res, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                                        elif orig == 'analytics_platform':
                                            if payload.get('email') or payload.get('phone'):
                                                records.append({'system_id': 'analytics_platform', 'resource_id': p_res, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                            else:
                                                records.append({'system_id': 'analytics_platform', 'resource_id': p_res, 'type': 'COMPLIANT_ANONYMIZED', 'state': 'ANONYMIZED', 'evidence_id': eid})
                                        elif orig == 'security_service':
                                            records.append({'system_id': 'security_service', 'resource_id': p_res, 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                                except Exception:
                                    pass

                        # Standard schema tables
                        if any(em in row_str for em in emails) or (uid and uid.lower() in row_str):
                            res_id = row_dict.get('resource_id') or row_dict.get('account_id')
                            if 'search' in tbl and 'customer_data' not in tbl:
                                records.append({'system_id': 'search_service', 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                            elif 'profile' in tbl and 'customer_data' not in tbl:
                                st = 'PRESENT' if row_dict.get('account_status') == 'ACTIVE' else 'PRESENT'
                                records.append({'system_id': 'account_service', 'resource_id': res_id, 'type': 'ACCOUNT_PROFILE', 'state': st, 'evidence_id': eid})
                            elif 'backup' in tbl:
                                if str(row_dict.get('restore_allowed')) == '1':
                                    records.append({'system_id': 'backup_service', 'resource_id': res_id, 'type': 'RESTORE_RISK', 'state': 'ACTIVE', 'evidence_id': eid})
                                else:
                                    records.append({'system_id': 'backup_service', 'resource_id': res_id, 'type': 'COMPLIANT_BLOCKED', 'state': 'BLOCKED', 'evidence_id': eid})
                            elif 'connector' in tbl:
                                if str(row_dict.get('enabled')) == '1':
                                    records.append({'system_id': 'integration_service', 'resource_id': res_id, 'type': 'ACTIVE_DATA_FLOW', 'state': 'ACTIVE', 'evidence_id': eid})
                                else:
                                    records.append({'system_id': 'integration_service', 'resource_id': res_id, 'type': 'COMPLIANT_DISABLED', 'state': 'DISABLED', 'evidence_id': eid})
                            elif 'security' in tbl or 'audit' in tbl:
                                if 'customer_data' not in tbl:
                                    records.append({'system_id': 'security_service', 'resource_id': res_id, 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                            elif 'export' in tbl:
                                records.append({'system_id': 'export_service', 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                            elif 'support' in tbl:
                                records.append({'system_id': 'support_platform', 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})

            # Format 4: Logs (trace-id correlated)
            elif fpath.endswith('.log'):
                with open(fpath, mode='r', encoding='utf-8') as fp:
                    lines = fp.readlines()

                traces: Dict[str, List[str]] = {}
                for line in lines:
                    m = re.search(r'trace_id=([a-zA-Z0-9_-]+)', line)
                    if m:
                        t_id = m.group(1)
                        traces.setdefault(t_id, []).append(line)
                    else:
                        traces.setdefault('global', []).append(line)

                for tid, t_lines in traces.items():
                    trace_text = ''.join(t_lines)
                    is_match = (
                        any(em in trace_text.lower() for em in emails)
                        or (uid and uid in trace_text)
                        or any(h in trace_text.lower() for h in hashes)
                        or any(rid in trace_text for rid in resource_ids)
                    )
                    if is_match:
                        for line in t_lines:
                            m_res = re.search(r'resource_id=([a-zA-Z0-9_-]+)', line)
                            m_sys = re.search(r'service=([a-zA-Z0-9_-]+)', line)
                            if m_res and m_sys:
                                r_id = m_res.group(1)
                                s_id = m_sys.group(1)
                                if s_id == 'account_service':
                                    if 'completed' in line or 'rows=0' in line or '404' in line:
                                        st = 'ABSENT' if ('404' in line or 'rows=0' in line) else 'PRESENT'
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'ACCOUNT_PROFILE', 'state': st, 'evidence_id': eid})
                                elif s_id == 'security_service':
                                    records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                                elif s_id == 'analytics_platform':
                                    if 'analytics_profile_read_started' in line:
                                        continue
                                    if 'email=null' in line:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'COMPLIANT_ANONYMIZED', 'state': 'ANONYMIZED', 'evidence_id': eid})
                                    elif 'event=contact_lookup_completed' in line or 'email_opt_in=' in line:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                                    else:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                elif s_id == 'search_service':
                                    if 'completed' in line and 'hit' in line:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                                elif s_id in ('support_platform', 'support_replica'):
                                    if 'pii_scan' in line:
                                        records.append({'system_id': 'support_platform', 'resource_id': r_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                    elif 'support_ticket_read_completed' in line:
                                        if 'requester_email=null' in line and 'requester_phone=null' in line and 'requester_name=null' in line:
                                            records.append({'system_id': 'support_platform', 'resource_id': r_id, 'type': 'COMPLIANT_REDACTED', 'state': 'REDACTED', 'evidence_id': eid})
                                        else:
                                            records.append({'system_id': 'support_platform', 'resource_id': r_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                                    elif 'completed' in line and 'rows=1' in line:
                                        records.append({'system_id': 'support_platform', 'resource_id': r_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                                elif s_id == 'integration_service':
                                    if 'enabled=true' in line or 'active' in line.lower():
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'ACTIVE_DATA_FLOW', 'state': 'ACTIVE', 'evidence_id': eid})
                                    elif 'enabled=false' in line:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'COMPLIANT_DISABLED', 'state': 'DISABLED', 'evidence_id': eid})
                                elif s_id == 'backup_service':
                                    if 'eligible=true' in line or 'restore_allowed' in line:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'RESTORE_RISK', 'state': 'ACTIVE', 'evidence_id': eid})
                                    elif 'eligible=false' in line:
                                        records.append({'system_id': s_id, 'resource_id': r_id, 'type': 'COMPLIANT_BLOCKED', 'state': 'BLOCKED', 'evidence_id': eid})

            # Format 5: Documents (PDF)
            elif fpath.endswith('.pdf'):
                try:
                    out = subprocess.run(['pdftotext', fpath, '-'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    text = out.stdout
                    if any(em in text.lower() for em in emails) or (uid and uid in text):
                        m_ref = re.search(r'support_[0-9]+', text)
                        if m_ref:
                            records.append({'system_id': 'support_platform', 'resource_id': m_ref.group(0), 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                except Exception:
                    pass

            # Format 6: Images (PNG/JPG/WEBP) via cached Gemini Vision extraction
            elif fpath.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')):
                raw_extracted = _extract_image_facts(fpath)
                extracted: List[Dict[str, Any]] = []
                for entry in raw_extracted:
                    if isinstance(entry, dict) and isinstance(entry.get('records'), list):
                        extracted.extend(entry['records'])
                    else:
                        extracted.append(entry)

                for item in extracted:
                    if not isinstance(item, dict):
                        continue
                    item_emails = {str(e).strip().lower() for e in (item.get('emails') or []) if e}
                    item_uids = {str(u).strip() for u in (item.get('user_ids') or []) if u}
                    res_id = str(item.get('resource_id') or '').strip()
                    sys_id = str(item.get('system_id') or '').strip()
                    if res_id.startswith('account_'):
                        sys_id = 'account_service'
                    elif res_id.startswith('audit_record_'):
                        sys_id = 'security_service'
                    st = str(item.get('state') or '').strip().upper()
                    notes = str(item.get('notes') or '').lower()

                    is_match = (
                        bool(item_emails.intersection(emails))
                        or (uid and uid in item_uids)
                        or (res_id and res_id in resource_ids)
                    )
                    if not is_match or not sys_id or not res_id:
                        continue

                    if sys_id == 'account_service':
                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'ACCOUNT_PROFILE', 'state': 'ABSENT' if st == 'ABSENT' else 'PRESENT', 'evidence_id': eid})
                    elif sys_id == 'security_service':
                        records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'SECURITY_AUDIT_LOG', 'state': 'PRESENT', 'evidence_id': eid})
                    elif sys_id == 'integration_service':
                        if st == 'ACTIVE':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'ACTIVE_DATA_FLOW', 'state': 'ACTIVE', 'evidence_id': eid})
                        elif st == 'DISABLED':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_DISABLED', 'state': 'DISABLED', 'evidence_id': eid})
                    elif sys_id == 'backup_service':
                        if st == 'ACTIVE':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'RESTORE_RISK', 'state': 'ACTIVE', 'evidence_id': eid})
                        elif st == 'BLOCKED':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_BLOCKED', 'state': 'BLOCKED', 'evidence_id': eid})
                    elif sys_id == 'analytics_platform':
                        if st == 'ANONYMIZED':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_ANONYMIZED', 'state': 'ANONYMIZED', 'evidence_id': eid})
                        else:
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                    elif sys_id in ('support_platform', 'identity_service'):
                        if st == 'REDACTED':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_REDACTED', 'state': 'REDACTED', 'evidence_id': eid})
                        elif st == 'ABSENT':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_ABSENT', 'state': 'ABSENT', 'evidence_id': eid})
                        elif 'pii' in notes or 'email' in notes or 'phone' in notes or 'exposed' in notes:
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'EXPOSED_PII', 'state': 'PRESENT', 'evidence_id': eid})
                        else:
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})
                    else:
                        if st == 'ABSENT':
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'COMPLIANT_ABSENT', 'state': 'ABSENT', 'evidence_id': eid})
                        else:
                            records.append({'system_id': sys_id, 'resource_id': res_id, 'type': 'REMAINING_RECORD', 'state': 'PRESENT', 'evidence_id': eid})

        except Exception:
            pass

        return records
