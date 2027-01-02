// Reads and writes the parts of a compose file that the form has no field
// for. They have to come out as they went in, so a value keeps its text: YAML
// readers do not agree on what an unquoted 0644 or 22:22 is, and the one of
// Docker is not the one used here.

import yaml from "js-yaml";

// An unquoted value that some YAML reader takes for something else than text.
export class RawScalar {
  readonly text: string;
  constructor(text: string) {
    this.text = text;
  }
  // js-yaml turns keys into text, but refuses plain objects as a key.
  get [Symbol.toStringTag]() {
    return "RawScalar";
  }
  toString() {
    return this.text;
  }
}

const NOT_TEXT =
  /^(?:|~|null|y|n|yes|no|true|false|on|off|[-+]?\.(?:inf|nan)|[-+]?\.?[0-9].*)$/i;

const isNotText = (data: unknown): boolean =>
  typeof data === "string" && NOT_TEXT.test(data);

const COMPOSE_SCHEMA = yaml.FAILSAFE_SCHEMA.extend({
  implicit: [
    new yaml.Type("tag:yaml.org,2002:merge", {
      kind: "scalar",
      resolve: (data: unknown) => data === "<<",
    }),
    new yaml.Type("tag:vulquantafs,2026:raw", {
      kind: "scalar",
      resolve: isNotText,
      construct: (data: string) => new RawScalar(data),
      predicate: (value: unknown) => value === null || value instanceof RawScalar,
      represent: (value: unknown) => (value === null ? "null" : String(value)),
    }),
  ],
});

export const readYaml = (text: string): unknown =>
  yaml.load(text, { schema: COMPOSE_SCHEMA });

// ``value`` as lines of YAML, each with ``indent`` spaces in front.
export const yamlLines = (value: unknown, indent: number): string[] =>
  yaml
    .dump(value, { schema: COMPOSE_SCHEMA, lineWidth: -1, noRefs: true, quotingType: '"' })
    .trimEnd()
    .split("\n")
    .map((line) => (line ? " ".repeat(indent) + line : ""));
