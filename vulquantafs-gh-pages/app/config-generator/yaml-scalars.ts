import yaml from "js-yaml";

// The server reads config.yaml with PyYAML (YAML 1.1). An unquoted value such
// as `password: 0123` is an integer there (83), and the server turns it into
// the text "83". The importer reads everything as text (FAILSAFE_SCHEMA), so
// it needs to know which values were unquoted to arrive at the same text.

/** An unquoted scalar that PyYAML would not read as a string. */
export class PlainScalar {
  readonly text: string;
  constructor(text: string) {
    this.text = text;
  }
}

const BOOL = /^(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$/;
const TRUE = /^(?:yes|Yes|YES|true|True|TRUE|on|On|ON)$/;
const NULL = /^(?:~|null|Null|NULL|)$/;
const INT =
  /^(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$/;
const FLOAT =
  /^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$/;
const TIMESTAMP =
  /^(?:[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]|[0-9][0-9][0-9][0-9]-[0-9][0-9]?-[0-9][0-9]?(?:[Tt]|[ \t]+)[0-9][0-9]?:[0-9][0-9]:[0-9][0-9](?:\.[0-9]*)?(?:[ \t]*(?:Z|[-+][0-9][0-9]?(?::[0-9][0-9])?))?)$/;

const isPyImplicit = (text: string): boolean =>
  BOOL.test(text) ||
  NULL.test(text) ||
  INT.test(text) ||
  FLOAT.test(text) ||
  TIMESTAMP.test(text);

/**
 * For yaml.dump: js-yaml quotes strings that look like YAML 1.2 values, but
 * PyYAML (YAML 1.1) also reads e.g. 2024_ or 0x_ as numbers. With this schema
 * every string PyYAML would not read back as a string is quoted.
 */
export const PYYAML_DUMP_SCHEMA = yaml.DEFAULT_SCHEMA.extend({
  implicit: [
    new yaml.Type("tag:vulquantafs,2026:pyyaml-implicit", {
      kind: "scalar",
      resolve: (data: unknown) => typeof data === "string" && isPyImplicit(data),
      construct: (data: string) => data,
    }),
  ],
});

/** FAILSAFE, except that unquoted non-string scalars come back as PlainScalar. */
export const PLAIN_SCALAR_SCHEMA = yaml.FAILSAFE_SCHEMA.extend({
  implicit: [
    new yaml.Type("tag:vulquantafs,2026:plain", {
      kind: "scalar",
      resolve: (data: unknown) => typeof data === "string" && isPyImplicit(data),
      construct: (data: string) => new PlainScalar(data),
    }),
  ],
});

const pyInt = (raw: string): string => {
  let text = raw.replace(/_/g, "");
  let sign = "";
  if (text[0] === "-" || text[0] === "+") {
    if (text[0] === "-") sign = "-";
    text = text.slice(1);
  }
  let value: bigint;
  if (text === "0") value = BigInt(0);
  else if (text.startsWith("0b")) value = BigInt(text);
  else if (text.startsWith("0x")) value = BigInt(text);
  else if (text.includes(":")) {
    value = text
      .split(":")
      .reduce((acc, part) => acc * BigInt(60) + BigInt(part), BigInt(0));
  } else if (text.startsWith("0")) value = BigInt("0o" + text.slice(1));
  else value = BigInt(text);
  return value === BigInt(0) ? "0" : sign + value.toString();
};

// Python's repr() of a float: the shortest round-trip digits, with ".0" on
// whole numbers and an exponent (two digits at least) outside [1e-4, 1e16).
const pyFloatRepr = (x: number): string => {
  if (Number.isNaN(x)) return "nan";
  if (!Number.isFinite(x)) return x > 0 ? "inf" : "-inf";
  if (x === 0) return Object.is(x, -0) ? "-0.0" : "0.0";
  const abs = Math.abs(x);
  if (abs >= 1e16 || abs < 1e-4) {
    const [mantissa, exp] = x.toExponential().split("e");
    const sign = exp[0] === "-" ? "-" : "+";
    return `${mantissa}e${sign}${exp.replace(/^[-+]/, "").padStart(2, "0")}`;
  }
  const s = String(x);
  return s.includes(".") ? s : `${s}.0`;
};

const pyFloat = (raw: string): string => {
  let text = raw.replace(/_/g, "").toLowerCase();
  let sign = 1;
  if (text[0] === "-" || text[0] === "+") {
    if (text[0] === "-") sign = -1;
    text = text.slice(1);
  }
  if (text === ".inf") return pyFloatRepr(sign * Infinity);
  if (text === ".nan") return "nan";
  if (text.includes(":")) {
    const parts = text.split(":");
    const value = parts.reduce((acc, part) => acc * 60 + parseFloat(part), 0);
    return pyFloatRepr(sign * value);
  }
  return pyFloatRepr(sign * parseFloat(text));
};

/**
 * The text the server uses for an unquoted credential, or `null` for no
 * credential. `exact: false` when this importer cannot tell for sure
 * (timestamps, which PyYAML turns into dates).
 */
export const serverText = (
  scalar: PlainScalar
): { text: string | null; exact: boolean } => {
  const raw = scalar.text;
  if (NULL.test(raw)) return { text: null, exact: true };
  if (BOOL.test(raw)) return { text: TRUE.test(raw) ? "True" : "False", exact: true };
  if (INT.test(raw)) return { text: pyInt(raw), exact: true };
  if (FLOAT.test(raw)) return { text: pyFloat(raw), exact: true };
  return { text: raw, exact: false };
};
