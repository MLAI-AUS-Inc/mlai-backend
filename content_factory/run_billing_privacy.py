"""Project legacy worker output for readers who may be different from the payer."""
import re


# These fields have appeared in wallet responses, dispatch stamps and the
# snake_case / camelCase worker wrappers. The run's public receipt gives the
# charge and refund state separately. No run reader needs a wallet snapshot.
_PRIVATE = frozenset({
    "balance", "balancepoints", "currentbalance", "availablebalance", "pointsbalance",
    "roopointsbalance", "roobalancepoints", "shortfallpoints", "digitalservicebalancemicroroo",
    "billingaccount", "signedinaccount", "billingemail", "billinguser", "billinguserid",
    "billingfounder", "billingcontact", "payer", "payeremail", "payerid", "payerbalance",
    "companybilling", "roopointsbillinguserid", "roopointsrequestedbyuserid", "roopointsledgerid",
})
_DIAGNOSTIC = frozenset({
    "diagnostics", "verificationsummary", "technicalerror", "contentfactoryresponse",
    "error", "errors", "message", "detail", "warnings", "blockingreason", "stalereason",
    "errormessage", "usermessage", "failure", "artifacts",
})
_WALLET_TEXT = re.compile(
    r"(?:current|available|payer|roo_?points)_?balance|billing_?(?:account|email|user)|"
    r"signed_?in_?account|shortfall_?points|\bbalance\b(?:\s+(?:is|of))?\W+\d|"
    r"\b(?:you have|your startup has)\s+\d[\d,]*\s*(?:(?:roo\s+)?points?\b|[.!]|$)|"
    r"\byou need\s+\d+ more points?",
    re.IGNORECASE,
)
_CHECK = "Check the points for this request."


def public_run_payload(value, *, diagnostic=False):
    """Remove wallet data from shared runs, keeping stored worker evidence unchanged.

    Older HTTP failures copied the same response into nested diagnostics and
    stringified it into error messages, step output and blocking reasons. Do
    not treat a run's initiator or the currently configured payer as its reader.
    """
    if isinstance(value, dict):
        cleaned = {}
        for name, item in value.items():
            key = str(name).replace("_", "").casefold()
            if key in _PRIVATE:
                continue
            if diagnostic and key in {"email", "contact", "useremail", "accountemail", "phone"}:
                continue
            cleaned[name] = public_run_payload(item, diagnostic=diagnostic or key in _DIAGNOSTIC)
        return cleaned
    if isinstance(value, list):
        return [public_run_payload(item, diagnostic=diagnostic) for item in value]
    if diagnostic and isinstance(value, str):
        if _WALLET_TEXT.search(value):
            return _CHECK
        if "@" in value:
            return "Check this request for details."
    return value
