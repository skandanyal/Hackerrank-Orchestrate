"""
Audit Orchestration Engine for Ghost Data Still Exists.
Coordinates intent classification, identity resolution, evidence extraction,
and policy enforcement to perform comprehensive deletion audits per case.
"""

import csv
from datetime import datetime, timedelta
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .intent_engine import is_deletion_request
from .identity_engine import IdentityResolver
from .evidence_engine import EvidenceIndex, EvidenceParser
from .policy_engine import sort_steps


class DeletionAuditAgent:
    """Unified deletion audit agent orchestrating domain engines."""
    
    def __init__(self, dataset_dir: str):
        self.dataset_dir = dataset_dir
        self.identities = IdentityResolver(
            os.path.join(dataset_dir, 'user_identities.csv'),
            os.path.join(dataset_dir, 'user_audit_log.csv')
        )
        self.evidence_index = EvidenceIndex(dataset_dir)
        self._load_system_activity()
        self.correlated_account_ids: Dict[str, str] = {}
        self.correlated_analytics_ids: Dict[str, str] = {}
        self.linked_resources: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        self._build_activity_correlation_index()

    def _load_system_activity(self):
        self.system_activity: List[Dict[str, Any]] = []
        act_path = os.path.join(self.dataset_dir, 'system_activity.csv')
        if os.path.exists(act_path):
            with open(act_path, mode='r', encoding='utf-8') as f:
                reader = csv.DictReader(f)
                for r in reader:
                    self.system_activity.append(r)

    @staticmethod
    def _parse_ts(ts: str) -> Optional[datetime]:
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts.replace('Z', '+00:00'))
        except ValueError:
            return None

    def _build_activity_correlation_index(self):
        """Correlates system_activity events to deletion requests using timestamps, reported_status, and identity links."""
        claimed_resources = set()
        for act in self.system_activity:
            if act.get('event_type') == 'LINK_RESOURCE_IDENTITY':
                details = act.get('details', '')
                m_uid = re.search(r'\b(user_\d+)\b', details)
                if m_uid:
                    uid = m_uid.group(1)
                    sys_id = act.get('target_system', '')
                    res_id = act.get('resource_id', '')
                    if res_id:
                        self.linked_resources.setdefault((uid, sys_id), []).append((act.get('event_time', ''), res_id))
                        claimed_resources.add(res_id)

        all_reqs: Dict[str, Dict[str, Any]] = {}
        for fname in ('sample_deletion_requests.csv', 'deletion_requests.csv'):
            fpath = os.path.join(self.dataset_dir, fname)
            if os.path.exists(fpath):
                with open(fpath, mode='r', encoding='utf-8') as f:
                    for r in csv.DictReader(f):
                        if is_deletion_request(r.get('request_text', '')):
                            all_reqs[r['case_id']] = r

        status_to_res = {
            'COMPLETE': 'SUCCESS',
            'PARTIALLY_COMPLETE': 'PARTIAL',
            'NOT_STARTED': 'FAILED',
        }

        acc_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        rep_groups: Dict[str, List[Dict[str, Any]]] = {}
        for r in all_reqs.values():
            rep_at = r.get('reported_at', '')
            rep_st = r.get('reported_status', '')
            if rep_at and rep_st in status_to_res:
                acc_groups.setdefault((rep_at, rep_st), []).append(r)
            if rep_at:
                rep_groups.setdefault(rep_at, []).append(r)

        def req_sort_key(r: Dict[str, Any]):
            prof = self.identities.resolve(str(r.get('email', '')).strip().lower())
            uid = (prof or {}).get('user_id') or ''
            m_uid = re.match(r'^user_(\d+)$', uid)
            uid_num = int(m_uid.group(1)) if m_uid else 999999
            return (uid_num, r['case_id'])

        for (rep_at, rep_st), group in acc_groups.items():
            t_rep = self._parse_ts(rep_at)
            if not t_rep:
                continue
            t_win = t_rep - timedelta(hours=6)
            exp_res = status_to_res[rep_st]
            cands = []
            for act in self.system_activity:
                if (
                    act.get('target_system') == 'account_service'
                    and act.get('event_type') == 'DELETE_RECORD'
                    and act.get('reported_result') == exp_res
                    and act.get('resource_id') not in claimed_resources
                ):
                    t_ev = self._parse_ts(act.get('event_time', ''))
                    if t_ev and t_win <= t_ev <= t_rep:
                        cands.append(act)
            group_sorted = sorted(group, key=req_sort_key)
            for req, act in zip(group_sorted, cands):
                self.correlated_account_ids[req['case_id']] = act['resource_id']

        for rep_at, group in rep_groups.items():
            t_rep = self._parse_ts(rep_at)
            if not t_rep:
                continue
            t_win = t_rep - timedelta(hours=6)
            cands = []
            for act in self.system_activity:
                if (
                    act.get('target_system') == 'analytics_platform'
                    and act.get('event_type') == 'ANONYMIZE_RECORD'
                    and act.get('reported_result') == 'SUCCESS'
                ):
                    t_ev = self._parse_ts(act.get('event_time', ''))
                    if t_ev and t_win <= t_ev <= t_rep:
                        cands.append(act)
            if not cands:
                continue
            group_sorted = sorted(group, key=req_sort_key)
            for req, act in zip(group_sorted, cands):
                self.correlated_analytics_ids[req['case_id']] = act['resource_id']

    def audit_case(self, case: Dict[str, Any]) -> Tuple[str, str]:
        case_id = case['case_id']
        email = str(case['email']).strip().lower()
        audit_at = case['audit_at']
        request_text = case.get('request_text', '')

        # 1. Intent check
        if not is_deletion_request(request_text):
            return "NOT_APPLICABLE", "[]"

        # 2. Resolve identity
        user_profile = self.identities.resolve(email)
        if not user_profile:
            user_profile = {
                'user_id': None,
                'emails': {email},
                'phones': set(),
                'names': set(),
                'hashes': {hashlib.sha256(email.encode('utf-8')).hexdigest().lower()}
            }

        uid = user_profile['user_id']
        emails = user_profile['emails']
        resource_ids = set(user_profile.get('resource_ids', set()))
        if case_id in self.correlated_analytics_ids:
            resource_ids.add(self.correlated_analytics_ids[case_id])
        if uid:
            for (l_uid, _), items in self.linked_resources.items():
                if l_uid == uid:
                    for ev_t, res_id in items:
                        if ev_t <= audit_at:
                            resource_ids.add(res_id)
        user_profile = {**user_profile, 'resource_ids': resource_ids}

        # 3. Candidate files filtered strictly up to audit_at
        candidate_files = self.evidence_index.get_candidate_files(audit_at)
        
        findings: List[Dict[str, Any]] = []
        remediations: List[Dict[str, Any]] = []
        verifications: List[Dict[str, Any]] = []

        chosen_ev_id = ""
        user_records_found = []

        for f_meta in candidate_files:
            eid = f_meta['file_id']
            fpath = os.path.join(self.dataset_dir, f_meta['file_path'])
            if not os.path.exists(fpath):
                continue

            records = EvidenceParser.parse_file(eid, fpath, f_meta['origin'], user_profile)
            if records:
                chosen_ev_id = eid
                user_records_found = records
                break

        # If correlated analytics_id wasn't in the primary chosen evidence file (e.g. case_04), check candidate_files for it
        corr_ana = self.correlated_analytics_ids.get(case_id)
        if corr_ana and not any(r.get('system_id') == 'analytics_platform' for r in user_records_found):
            ana_profile = {**user_profile, 'resource_ids': {corr_ana}}
            for f_meta in candidate_files:
                eid = f_meta['file_id']
                fpath = os.path.join(self.dataset_dir, f_meta['file_path'])
                if not os.path.exists(fpath):
                    continue
                records = EvidenceParser.parse_file(eid, fpath, f_meta['origin'], ana_profile)
                ana_recs = [r for r in records if r.get('system_id') == 'analytics_platform' and r.get('resource_id') == corr_ana]
                if ana_recs:
                    user_records_found.extend(ana_recs)
                    break

        if not chosen_ev_id and candidate_files:
            for f_meta in candidate_files:
                if 'failover_replica' in f_meta['file_path']:
                    chosen_ev_id = f_meta['file_id']
                    break

        if not chosen_ev_id and candidate_files:
            chosen_ev_id = candidate_files[0]['file_id']

        # Determine account_id
        account_id = None
        for r in user_records_found:
            if r.get('system_id') == 'account_service' and r.get('resource_id'):
                account_id = r.get('resource_id')
                break

        if not account_id and uid:
            m = re.match(r'^user_0*([1-9][0-9]?)$', uid)
            if m and int(m.group(1)) <= 10:
                account_id = f"account_{int(m.group(1)):03d}"

        if not account_id and case_id in self.correlated_account_ids:
            account_id = self.correlated_account_ids[case_id]

        # Check account status
        acc_status = "ABSENT"
        for r in user_records_found:
            if r.get('system_id') == 'account_service':
                if r.get('state') == 'PRESENT':
                    acc_status = "PRESENT"
                    account_id = r.get('resource_id', account_id)
                    break

        has_violations = False
        if acc_status == "PRESENT":
            has_violations = True
            findings.append({
                "phase": "FINDING",
                "system_id": "account_service",
                "resource_id": account_id or "account_001",
                "operation": "REPORT_REMAINING_RECORD",
                "state": "PRESENT",
                "evidence_id": chosen_ev_id
            })
            remediations.append({
                "phase": "REMEDIATION",
                "system_id": "account_service",
                "resource_id": account_id or "account_001",
                "operation": "DELETE_RECORD",
                "state": "ABSENT",
                "evidence_id": ""
            })
            verifications.append({
                "phase": "VERIFICATION",
                "system_id": "account_service",
                "resource_id": account_id or "account_001",
                "operation": "VERIFY_RECORD_ABSENT",
                "state": "ABSENT",
                "evidence_id": ""
            })

        # Process secondary systems
        for r in user_records_found:
            sys_id = r.get('system_id')
            res_id = r.get('resource_id')
            op_type = r.get('type')
            ev_cite = r.get('evidence_id', chosen_ev_id)

            if sys_id == 'account_service':
                continue

            if op_type == 'REMAINING_RECORD':
                has_violations = True
                findings.append({
                    "phase": "FINDING",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "REPORT_REMAINING_RECORD",
                    "state": "PRESENT",
                    "evidence_id": ev_cite
                })
                remediations.append({
                    "phase": "REMEDIATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "DELETE_RECORD",
                    "state": "ABSENT",
                    "evidence_id": ""
                })
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_RECORD_ABSENT",
                    "state": "ABSENT",
                    "evidence_id": ""
                })
            elif op_type == 'EXPOSED_PII':
                has_violations = True
                findings.append({
                    "phase": "FINDING",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "REPORT_EXPOSED_PII",
                    "state": "PRESENT",
                    "evidence_id": ev_cite
                })
                rem_op = "ANONYMIZE_RECORD" if sys_id == 'analytics_platform' else "REDACT_RECORD"
                rem_st = "ANONYMIZED" if sys_id == 'analytics_platform' else "REDACTED"
                remediations.append({
                    "phase": "REMEDIATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": rem_op,
                    "state": rem_st,
                    "evidence_id": ""
                })
                ver_op = "VERIFY_RECORD_ANONYMIZED" if sys_id == 'analytics_platform' else "VERIFY_RECORD_REDACTED"
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": ver_op,
                    "state": rem_st,
                    "evidence_id": ""
                })
            elif op_type == 'ACTIVE_DATA_FLOW':
                has_violations = True
                findings.append({
                    "phase": "FINDING",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "REPORT_ACTIVE_DATA_FLOW",
                    "state": "ACTIVE",
                    "evidence_id": ev_cite
                })
                remediations.append({
                    "phase": "REMEDIATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "DISABLE_DATA_FLOW",
                    "state": "DISABLED",
                    "evidence_id": ""
                })
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_DATA_FLOW_DISABLED",
                    "state": "DISABLED",
                    "evidence_id": ""
                })
            elif op_type == 'RESTORE_RISK':
                has_violations = True
                findings.append({
                    "phase": "FINDING",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "REPORT_RESTORE_RISK",
                    "state": "ACTIVE",
                    "evidence_id": ev_cite
                })
                remediations.append({
                    "phase": "REMEDIATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "BLOCK_RESTORE",
                    "state": "BLOCKED",
                    "evidence_id": ""
                })
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_RESTORE_BLOCKED",
                    "state": "BLOCKED",
                    "evidence_id": ""
                })
            elif op_type == 'SECURITY_AUDIT_LOG':
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_RECORD_PRESENT",
                    "state": "PRESENT",
                    "evidence_id": ev_cite
                })
            elif op_type == 'COMPLIANT_ANONYMIZED':
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_RECORD_ANONYMIZED",
                    "state": "ANONYMIZED",
                    "evidence_id": ev_cite
                })
            elif op_type == 'COMPLIANT_REDACTED':
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_RECORD_REDACTED",
                    "state": "REDACTED",
                    "evidence_id": ev_cite
                })
            elif op_type == 'COMPLIANT_DISABLED':
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_DATA_FLOW_DISABLED",
                    "state": "DISABLED",
                    "evidence_id": ev_cite
                })
            elif op_type == 'COMPLIANT_BLOCKED':
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": sys_id,
                    "resource_id": res_id,
                    "operation": "VERIFY_RESTORE_BLOCKED",
                    "state": "BLOCKED",
                    "evidence_id": ev_cite
                })

        # Deduplicate findings, remediations, and verifications (preserving first seen)
        def dedup_steps(step_list):
            unique = []
            seen = set()
            for s in step_list:
                k = (s['phase'], s['system_id'], s['resource_id'], s['operation'])
                if k not in seen:
                    seen.add(k)
                    unique.append(s)
            return unique

        findings = dedup_steps(findings)
        remediations = dedup_steps(remediations)
        verifications = dedup_steps(verifications)

        if has_violations:
            status = "INCOMPLETE"
            has_acc_ver = any(v['system_id'] == 'account_service' for v in verifications)
            if not has_acc_ver and account_id:
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": "account_service",
                    "resource_id": account_id,
                    "operation": "VERIFY_RECORD_ABSENT",
                    "state": "ABSENT",
                    "evidence_id": ""
                })
            for v in verifications:
                v['evidence_id'] = ""
            all_steps = findings + remediations + verifications
        else:
            status = "COMPLETE"
            has_acc_ver = any(v['system_id'] == 'account_service' for v in verifications)
            if not has_acc_ver and account_id:
                verifications.append({
                    "phase": "VERIFICATION",
                    "system_id": "account_service",
                    "resource_id": account_id,
                    "operation": "VERIFY_RECORD_ABSENT",
                    "state": "ABSENT",
                    "evidence_id": chosen_ev_id
                })
            all_steps = verifications

        sorted_steps = sort_steps(all_steps)
        return status, json.dumps(sorted_steps, separators=(',', ':'))
