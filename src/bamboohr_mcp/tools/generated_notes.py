"""Vendor wording and flags read by generated.py (see _hook)."""
from .generated_ops import OPS

NEVER_SERVED = frozenset()
# Create Webhook answers with the webhook's privateKey, shown once; no other tool returns it.
REVEALS = frozenset(("bamboohr_create_webhook",))
# A blank 200 to a change confirms nothing; the client reports real 201/202/204 answers itself.
EMPTY_WRITE_UNKNOWN = True


def _effect(op):
    m = op["method"]
    if m == "DELETE":
        return "Deletes the target in BambooHR; it cannot be restored through this server."
    if op["cls"] == "high_risk":
        return "Removes or irreversibly changes data in BambooHR; it cannot be restored through this server."
    if m in ("PUT", "PATCH"):
        return "Changes the target in BambooHR: the fields sent replace the current values and the old values are not kept."
    return "Creates or triggers something in BambooHR; running it twice may do it twice."


EFFECTS = {op["name"]: _effect(op) for op in OPS if op["cls"] in ("write", "high_risk")}
EFFECTS["bamboohr_create_webhook"] = ("Creates a webhook; remove it with bamboohr_delete_webhook. "
                                      "The answer carries the private key in plain text, shown only once: do not log or share it.")

# Binary and multipart operations (file upload/download, photos, PDF export, bulk import files) are not generated:
# the generic client sends text or JSON bodies only and tools return text.
EXCLUDED = {}  # no entry: those operations simply have no tool
