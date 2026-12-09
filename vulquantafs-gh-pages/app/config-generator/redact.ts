// Strips the credentials from a generated config object, so bug reports can
// be shared without the secrets.
//
// Key names stay intact so the report still reads as a config; non-empty
// credentials are replaced with ``<redacted>``. What counts as a secret by
// key name: api_hash, access_token and the tokens (Telegram bot -- the
// singular ``token`` included -- and Discord), the user passwords, the jwt
// secret and an inline encryption passphrase. A passphrase_env stays
// readable: it names where the secret lives. Proxy URLs (the ``proxy``
// keys of the network block) keep scheme/host/port but lose their
// userinfo, like the server-side redaction in vulquantafs/config_ext.py.
const REDACTED = "<redacted>";

const SECRET_YAML_KEYS = [
  "api_hash",
  "access_token",
  "bot_tokens",
  "passphrase",
  "password",
  "secret",
  "token",
  "tokens",
];

const redactProxyUrl = (url: string): string =>
  url.replace(/^([a-z][a-z0-9+.-]*:\/\/)[^/@\s]+@/i, `$1${REDACTED}@`);

export const redactSecrets = (node: unknown): unknown => {
  if (Array.isArray(node)) return node.map(redactSecrets);
  if (node === null || typeof node !== "object") return node;
  return Object.fromEntries(
    Object.entries(node).map(([key, value]) => {
      if (!SECRET_YAML_KEYS.includes(key)) {
        if (key === "proxy" && typeof value === "string") {
          return [key, redactProxyUrl(value)];
        }
        return [key, redactSecrets(value)];
      }
      return [
        key,
        Array.isArray(value)
          ? value.map((v) =>
              typeof v === "string" && v.trim() !== "" ? REDACTED : v
            )
          : typeof value === "string" && value.trim() !== ""
          ? REDACTED
          : value,
      ];
    })
  );
};
