// Strips the credentials from a generated config object, so bug reports can
// be shared without the secrets. Mirrors vulquantafs/utils/redact.py.
//
// Key names stay intact so the report still reads as a config. Everything
// under a secret key is replaced with ``<redacted>``, and so is the password
// of any url (proxies). A passphrase_env stays readable: it names where the
// secret lives.
const REDACTED = "<redacted>";

const SECRET_KEYS = [
  "access_token",
  "api_hash",
  "bot_token",
  "bot_tokens",
  "passphrase",
  "password",
  "secret",
  "session_string",
  "token",
  "tokens",
];

const URL_USERINFO = /([a-z][a-z0-9+.-]*:\/\/)([^/\s'"]+)@/gi;

// Userinfo without a ":" is masked as a whole: it is usually a token.
const redactText = (text: string): string =>
  text.replace(URL_USERINFO, (_match, scheme: string, userinfo: string) => {
    const colon = userinfo.indexOf(":");
    const masked =
      colon === -1 ? REDACTED : `${userinfo.slice(0, colon)}:${REDACTED}`;
    return `${scheme}${masked}@`;
  });

const maskAll = (value: unknown): unknown => {
  if (Array.isArray(value)) return value.map(maskAll);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, maskAll(item)])
    );
  }
  return value === null || value === undefined || value === ""
    ? value
    : REDACTED;
};

export const redactSecrets = (node: unknown): unknown => {
  if (Array.isArray(node)) return node.map(redactSecrets);
  if (typeof node === "string") return redactText(node);
  if (node === null || typeof node !== "object") return node;
  return Object.fromEntries(
    Object.entries(node).map(([key, value]) => [
      key,
      SECRET_KEYS.includes(key) ? maskAll(value) : redactSecrets(value),
    ])
  );
};
