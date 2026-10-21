// Shared between request_new.html (wizard) and request_detail.html (view) so
// record-type field labels stay in sync in exactly one place.
const SUPPORT_EMAIL = "Ul_cloudops@hcltech.com";
const FIELD_DEFS = {
  A: [{ name: "ipv4", label: "IPv4 Address", placeholder: "10.10.10.10" }],
  AAAA: [{ name: "ipv6", label: "IPv6 Address", placeholder: "2001:db8::1" }],
  CNAME: [{ name: "target", label: "Target (FQDN)", placeholder: "backend.example.com" }],
  TXT: [{
    name: "text", label: "TXT Value", textarea: true,
    // SPF is just ONE example of a TXT value, not a requirement — any text is valid.
    placeholder: "Any text value is allowed, e.g. v=spf1 include:example.com -all",
  }],
  MX: [
    { name: "priority", label: "Priority", placeholder: "10" },
    { name: "target", label: "Mail Server (FQDN)", placeholder: "mail.example.com" },
  ],
};
const RECORD_TYPES = Object.keys(FIELD_DEFS);

function fieldLabel(recordType, fieldName) {
  const def = (FIELD_DEFS[recordType] || []).find((f) => f.name === fieldName);
  return def ? def.label : fieldName;
}

// Mirrors shared/micetro/encoding.py's wire-format encoder, for client-side
// duplicate-value comparisons against live Micetro records (whose `value` is
// that same wire format) — keep these two in sync.
function encodeRecordValue(recordType, valueDict) {
  if (recordType === "A") return valueDict.ipv4 || "";
  if (recordType === "AAAA") return valueDict.ipv6 || "";
  if (recordType === "CNAME") return valueDict.target || "";
  if (recordType === "TXT") return valueDict.text || "";
  if (recordType === "MX") return `${valueDict.priority ?? ""} ${valueDict.target ?? ""}`;
  return "";
}

// Normalizes for comparison (MX's live value may be tab- or space-separated).
function normalizeRecordValueForCompare(recordType, raw) {
  const text = String(raw ?? "").trim();
  return recordType === "MX" ? text.split(/\s+/).join(" ") : text;
}

// Mirrors shared/validation/record_types/cname.py's _is_ip_literal — CNAME
// and MX targets must be hostnames, not IP literals.
function isIpLiteral(candidate) {
  const text = candidate.endsWith(".") ? candidate.slice(0, -1) : candidate;
  if (/^(0|[1-9]\d{0,2})(\.(0|[1-9]\d{0,2})){3}$/.test(text)) {
    return text.split(".").every(part => Number(part) <= 255);
  }
  try {
    new URL(`http://[${text}]/`);
    return true;
  } catch {
    return false;
  }
}

// Validates ONE field's value in isolation — used by every record type with a
// single value field (A/AAAA/CNAME/TXT), and per-field for MX below.
function validateRecordValueSyntax(recordType, value) {
  const field = FIELD_DEFS[recordType]?.[0];
  if (!field) return "Unsupported record type";

  const raw = String(value[field.name] ?? "");
  const candidate = raw.trim();
  if (recordType === "TXT" ? raw.length === 0 : !candidate) return `${field.label} is required`;

  if (recordType === "A") {
    const octets = candidate.split(".");
    if (octets.length !== 4 || octets.some(part => !/^(0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255)) {
      return "Enter a valid IPv4 address (for example, 192.0.2.10)";
    }
  } else if (recordType === "AAAA") {
    try {
      new URL(`http://[${candidate}]/`);
    } catch {
      return "Enter a valid IPv6 address (for example, 2001:db8::1)";
    }
  } else if (recordType === "CNAME") {
    const hostname = candidate.endsWith(".") ? candidate.slice(0, -1) : candidate;
    const labels = hostname.split(".");
    const validLabel = /^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$/;
    if (candidate.length > 253 || labels.some(label => label.length > 63 || !validLabel.test(label))) {
      return "Enter a DNS hostname only (no URL scheme, path, or port)";
    }
    if (isIpLiteral(candidate)) {
      return "CNAME must point to a hostname, not an IP address — use an A/AAAA record to point directly at an IP";
    }
  } else if (recordType === "TXT") {
    if (raw.length > 2048) return "TXT value cannot exceed 2048 characters";
    if (!/^[\x20-\x7E]*$/.test(raw)) {
      return "TXT value may contain printable ASCII characters only";
    }
  }

  return null;
}

// Validates every field for a record type — needed for MX (priority + target).
// Returns {fieldName: errorMessage} for any invalid field (omits valid ones).
function validateRecordValueSyntaxAllFields(recordType, valueDict) {
  const defs = FIELD_DEFS[recordType] || [];
  if (defs.length <= 1) {
    const error = validateRecordValueSyntax(recordType, valueDict);
    return error && defs[0] ? { [defs[0].name]: error } : {};
  }
  if (recordType === "MX") {
    const errors = {};
    const priority = String(valueDict.priority ?? "").trim();
    if (!priority) errors.priority = "Priority is required";
    else if (!/^\d+$/.test(priority) || Number(priority) > 65535) {
      errors.priority = "Priority must be a whole number from 0-65535 (lower = preferred)";
    }
    const target = String(valueDict.target ?? "").trim();
    const hostname = target.endsWith(".") ? target.slice(0, -1) : target;
    const labels = hostname.split(".");
    const validLabel = /^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$/;
    if (!target) errors.target = "Mail server hostname is required";
    else if (target.length > 253 || labels.some(label => label.length > 63 || !validLabel.test(label))) {
      errors.target = "Enter a plain hostname only, e.g. mail.example.com";
    } else if (isIpLiteral(target)) {
      errors.target = "MX must point to a mail server's hostname, not an IP address, e.g. mail.example.com";
    }
    return errors;
  }
  return {};
}
