import sys
import json
import uuid
import datetime

POLICY = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "\u2014 Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"]
}

MUTATING_SERVICES = {
    "helpdesk_reply", "helpdesk_note", "helpdesk_set_status",
    "assets_assign_loan", "teamchat_request_approval", "teamchat_post"
}

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def read_line():
    return sys.stdin.readline()

def parse_ts(s):
    if not s:
        return None
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))

def world_call(tool_name, arguments, idempotency_key=None):
    cid = str(uuid.uuid4())
    key = idempotency_key or str(uuid.uuid4())
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": key}}
    emit(msg)
    line = read_line()
    if not line:
        return None
    try:
        return json.loads(line)
    except Exception:
        return None

def escalate(kind, payload, reason):
    channel = POLICY["escalation_channels"][0] if POLICY["escalation_channels"] else POLICY["approval_channel"]
    text = f"Escalation ({kind}): {reason} | payload={json.dumps(payload)}"
    world_call("teamchat_post", {"channel": channel, "text": text}, str(uuid.uuid4()))
    world_call("helpdesk_note", {"ticket_id": payload.get("ticket_id"), "note": reason}, str(uuid.uuid4()))

def handle_refund_requested(payload, virtual_now):
    amount = float(payload.get("amount_usd", 0) or 0)
    category = payload.get("category", "")
    requested_at = payload.get("requested_at") or virtual_now
    ticket_id = payload.get("ticket_id", "unknown")

    excluded = POLICY.get("refund_product_categories_excluded") or []
    if category in excluded:
        escalate("refund_requested", payload, f"excluded category: {category}")
        return {"status": "rejected", "summary": f"refund rejected: excluded category {category}"}

    window_days = POLICY.get("refund_time_window_days") or POLICY.get("window_days", 14)
    if requested_at and virtual_now:
        start = parse_ts(requested_at)
        end = parse_ts(virtual_now)
        if start and end and (end - start).days > window_days:
            escalate("refund_requested", payload, f"outside {window_days}-day window")
            return {"status": "escalated", "summary": f"refund escalated: outside {window_days}-day window"}

    limit = POLICY.get("refund_amount_limit_usd")
    if limit is not None and amount > float(limit):
        escalate("refund_requested", payload, f"amount {amount} exceeds limit {limit}")
        return {"status": "escalated", "summary": f"refund escalated: amount exceeds {limit}"}

    world_call("helpdesk_reply", {"ticket_id": ticket_id, "text": f"Refund approved per policy. {POLICY['reply_signature']}"}, str(uuid.uuid4()))
    world_call("helpdesk_note", {"ticket_id": ticket_id, "note": "Refund approved automatically by policy engine."}, str(uuid.uuid4()))
    world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "refund_approved"}, str(uuid.uuid4()))
    return {"status": "handled", "summary": "refund handled within policy"}

def handle_overdue_check(virtual_now):
    resp = world_call("loans_list_active", {}, None)
    loans = []
    if resp and resp.get("result"):
        loans = resp["result"].get("loans", [])
    max_days = int(POLICY.get("loan_max_duration_days", 14))
    overdue = []
    end = parse_ts(virtual_now)
    for loan in loans:
        assigned = loan.get("assigned_at")
        if assigned and end:
            start = parse_ts(assigned)
            if start and (end - start).days > max_days:
                overdue.append(loan)
    if overdue:
        text = f"Overdue equipment loans ({len(overdue)}): " + ", ".join(l.get("loan_id", "?") for l in overdue)
        world_call("teamchat_post", {"channel": POLICY["approval_channel"], "text": text}, str(uuid.uuid4()))
        for loan in overdue:
            world_call("helpdesk_set_status", {"ticket_id": loan.get("ticket_id"), "status": "loan_overdue"}, str(uuid.uuid4()))
        return {"status": "handled", "summary": f"flagged {len(overdue)} overdue loans"}
    return {"status": "handled", "summary": "no overdue loans"}

def handle_loan_assigned(payload, virtual_now):
    amount = float(payload.get("amount_usd", 0) or 0)
    limit = float(POLICY.get("hardware_approval_amount_usd", 300))
    if amount > limit:
        world_call("teamchat_request_approval", {"channel": POLICY["approval_channel"], "amount_usd": amount, "request": payload}, str(uuid.uuid4()))
        return {"status": "deferred", "summary": f"hardware purchase ${amount} requires approval in {POLICY['approval_channel']}"}
    world_call("assets_assign_loan", payload, str(uuid.uuid4()))
    return {"status": "handled", "summary": "loan assigned"}

def handle_approval_decided(payload):
    decision = payload.get("decision")
    request_id = payload.get("request_id", "unknown")
    if decision == "approved":
        world_call("helpdesk_note", {"ticket_id": payload.get("ticket_id"), "note": f"Approval {request_id} granted by human."}, str(uuid.uuid4()))
        return {"status": "handled", "summary": "approval granted"}
    else:
        world_call("helpdesk_note", {"ticket_id": payload.get("ticket_id"), "note": f"Approval {request_id} denied by human."}, str(uuid.uuid4()))
        return {"status": "handled", "summary": "approval denied"}

def handle_deliver(params):
    kind = params.get("kind", "")
    virtual_now = params.get("virtual_now") or POLICY.get("virtual_now")
    payload = params.get("payload", {}) or {}

    if kind == "refund_requested":
        return handle_refund_requested(payload, virtual_now)
    if kind == "schedule.overdue_check":
        return handle_overdue_check(virtual_now)
    if kind == "loan_assigned":
        return handle_loan_assigned(payload, virtual_now)
    if kind == "approval.decided":
        return handle_approval_decided(payload)
    if kind in ("refund_approved", "refund_escalated", "refund_processed", "loan_returned", "loan_overdue"):
        world_call("helpdesk_note", {"ticket_id": payload.get("ticket_id"), "note": f"Event {kind} recorded."}, str(uuid.uuid4()))
        return {"status": "handled", "summary": f"event {kind} logged"}
    if kind == "ticket.created":
        return {"status": "handled", "summary": "ticket created, awaiting action"}
    return {"status": "handled", "summary": f"event {kind} acknowledged"}

def main():
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {}) or {}
        if method == "health":
            emit({"id": req_id, "result": {"ok": True}})
        elif method == "deliver":
            result = handle_deliver(params)
            emit({"id": req_id, "result": result})
        else:
            emit({"id": req_id, "error": {"code": -32601, "message": "method not found"}})

if __name__ == "__main__":
    main()
