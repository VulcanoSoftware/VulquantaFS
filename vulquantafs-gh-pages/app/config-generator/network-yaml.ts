// Pure builders turning the generator's network/memory/admin form
// state into YAML-ready objects (issue #30). Kept separate from the
// (monolithic) generator page so the mapping is reviewable and matches
// vulquantafs/config_ext.py exactly:
//
//   network:
//     backends:
//       telegram: {proxy: "socks5h://...", kill_switch: true}
//   vulquantafs:
//     memory: {max_mb: 512}
//     users:
//       alice: {password: "...", admin: true}
//
// Empty/disabled entries are omitted entirely, so generated configs stay
// backwards compatible with servers that predate these blocks.

import {
  BackendNetworkForm,
  NetworkConfigForm,
  PROXY_SERVICES,
  UserConfig,
} from "./types";

type YamlObject = Record<string, unknown>;

const buildBackend = (value: BackendNetworkForm): YamlObject | undefined => {
  const proxy = value.proxy.trim();
  if (!proxy) return undefined;
  return {
    proxy,
    ...(value.kill_switch ? { kill_switch: true } : {}),
  };
};

// The top-level ``network:`` block, or undefined when every service is
// direct (the common case: no block at all, as before issue #30).
export const buildNetworkBlock = (
  network: NetworkConfigForm
): YamlObject | undefined => {
  const backends: Record<string, YamlObject> = {};
  for (const service of PROXY_SERVICES) {
    const entry = buildBackend(network[service]);
    if (entry) backends[service] = entry;
  }
  return Object.keys(backends).length > 0 ? { backends } : undefined;
};

// The ``vulquantafs.memory:`` block, or undefined for "no budget"
// (max_mb 0/unset in the form).
export const buildMemoryBlock = (maxMb: number): YamlObject | undefined =>
  Number.isFinite(maxMb) && maxMb > 0
    ? { max_mb: Math.floor(maxMb) }
    : undefined;

// One ``vulquantafs.users.<name>`` entry. ``admin`` is emitted only when
// true, so existing users gain nothing unless explicitly promoted.
export const buildUserEntry = (user: UserConfig): YamlObject => ({
  password: user.password,
  ...(user.readonly ? { readonly: true } : {}),
  ...(user.admin ? { admin: true } : {}),
});
