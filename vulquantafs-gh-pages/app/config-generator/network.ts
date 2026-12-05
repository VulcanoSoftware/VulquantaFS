// The "network" block of config.yaml: one optional outbound proxy per
// platform plus the kill switch. Pure functions, so the form, the YAML and
// the import all follow the same rules as the server (ProxyConfig in
// vulquantafs/config.py).

export const NETWORK_PLATFORMS = [
  "telegram",
  "discord",
  "github",
  "gitlab",
] as const;

export type NetworkPlatform = (typeof NETWORK_PLATFORMS)[number];

export const PROXY_PROTOCOLS = [
  "socks5h",
  "socks5",
  "socks4",
  "http",
  "https",
] as const;

export type ProxyProtocol = (typeof PROXY_PROTOCOLS)[number];

// Where the proxy runs, seen from VulquantaFS in its container.
export type ProxyLocation = "container" | "host";

export interface ProxyField {
  protocol: ProxyProtocol;
  location: ProxyLocation;
  // "[user:password@]host:port" exactly as typed; empty means direct. The
  // credentials are percent encoded only when the YAML is written.
  address: string;
}

export interface NetworkConfig {
  kill_switch: boolean;
  proxies: Record<NetworkPlatform, ProxyField>;
}

export const HOST_GATEWAY_NAME = "host.docker.internal";

const newProxyField = (): ProxyField => ({
  protocol: "socks5h",
  location: "container",
  address: "",
});

export const defaultNetwork = (): NetworkConfig => ({
  kill_switch: false,
  proxies: {
    telegram: newProxyField(),
    discord: newProxyField(),
    github: newProxyField(),
    gitlab: newProxyField(),
  },
});

// The Telegram libraries cannot talk TLS to a proxy.
export const protocolsFor = (
  platform: NetworkPlatform
): readonly ProxyProtocol[] =>
  platform === "telegram"
    ? PROXY_PROTOCOLS.filter((p) => p !== "https")
    : PROXY_PROTOCOLS;

const isProtocol = (value: string): value is ProxyProtocol =>
  (PROXY_PROTOCOLS as readonly string[]).includes(value);

interface AddressParts {
  user?: string;
  password?: string;
  host: string;
  port: string;
}

// Splits at the last "@", so a password may contain one.
const splitAddress = (address: string): AddressParts => {
  const text = address.trim();
  const at = text.lastIndexOf("@");
  const userinfo = at === -1 ? undefined : text.slice(0, at);
  const hostPort = text.slice(at + 1).replace(/\/$/, "");
  const match = /^(\[[^\]]*\]|[^:]*)(?::(.*))?$/.exec(hostPort);
  const parts: AddressParts = {
    host: match ? match[1] : hostPort,
    port: match?.[2] ?? "",
  };
  if (userinfo !== undefined) {
    const colon = userinfo.indexOf(":");
    parts.user = colon === -1 ? userinfo : userinfo.slice(0, colon);
    if (colon !== -1) parts.password = userinfo.slice(colon + 1);
  }
  return parts;
};

export const addressError = (address: string): string | undefined => {
  if (address.trim() === "") return undefined;
  const { host, port } = splitAddress(address);
  const validHost = /^(\[[0-9A-Fa-f:.]+\]|[^\s/?#@[\]:]+)$/.test(host);
  const number = Number(port);
  if (!validHost || !/^\d+$/.test(port) || number < 1 || number > 65535) {
    return "Expected host:port or user:password@host:port";
  }
  return undefined;
};

export const proxyError = (
  platform: NetworkPlatform,
  field: ProxyField
): string | undefined => {
  if (field.address.trim() === "") return undefined;
  if (!protocolsFor(platform).includes(field.protocol)) {
    return `${field.protocol} is not supported here; pick another protocol`;
  }
  return addressError(field.address);
};

// A pasted "scheme://..." url moves its scheme into the protocol dropdown
// and has its percent encoded credentials decoded.
export const applyAddressInput = (
  platform: NetworkPlatform,
  field: ProxyField,
  input: string
): ProxyField => {
  const match = /^\s*([A-Za-z][A-Za-z0-9+.-]*):\/\/(.*)$/.exec(input);
  if (!match) return { ...field, address: input };
  const scheme = match[1].toLowerCase();
  if (!isProtocol(scheme) || !protocolsFor(platform).includes(scheme)) {
    // Left as typed: the field shows an error instead of silently turning
    // it into a different protocol.
    return { ...field, address: input };
  }
  return { ...field, protocol: scheme, address: decodeAddress(match[2]) };
};

const decode = (value: string): string => {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
};

const decodeAddress = (address: string): string => {
  const text = address.trim().replace(/\/$/, "");
  const { user, password } = splitAddress(text);
  if (user === undefined) return text;
  const hostPort = text.slice(text.lastIndexOf("@") + 1);
  const auth =
    password === undefined
      ? decode(user)
      : `${decode(user)}:${decode(password)}`;
  return `${auth}@${hostPort}`;
};

const isLoopback = (host: string): boolean =>
  /^(localhost|127(\.\d{1,3}){3}|0\.0\.0\.0|\[::1?\])$/i.test(host);

// The host the server will connect to.
const effectiveHost = (field: ProxyField): string => {
  const { host } = splitAddress(field.address);
  return field.location === "host" && isLoopback(host)
    ? HOST_GATEWAY_NAME
    : host;
};

// The url written to config.yaml, or undefined for a direct connection. An
// invalid address is written too: the server then refuses the config, where
// leaving it out would silently connect without the proxy.
export const proxyUrl = (field: ProxyField): string | undefined => {
  const address = field.address.trim();
  if (address === "") return undefined;
  if (address.includes("://")) return address;
  if (addressError(address)) return `${field.protocol}://${address}`;
  const { user, password, port } = splitAddress(address);
  let auth = "";
  if (user !== undefined) {
    auth = encodeURIComponent(user);
    if (password !== undefined) auth += `:${encodeURIComponent(password)}`;
    auth += "@";
  }
  return `${field.protocol}://${auth}${effectiveHost(field)}:${port}`;
};

export const needsHostGateway = (network: NetworkConfig): boolean =>
  NETWORK_PLATFORMS.some((platform) => {
    const field = network.proxies[platform];
    return (
      field.address.trim() !== "" &&
      effectiveHost(field).toLowerCase() === HOST_GATEWAY_NAME
    );
  });

export interface NetworkYaml {
  kill_switch?: boolean;
  backends?: Partial<Record<NetworkPlatform, string>>;
}

export const networkYaml = (network: NetworkConfig): NetworkYaml | undefined => {
  const backends: Partial<Record<NetworkPlatform, string>> = {};
  NETWORK_PLATFORMS.forEach((platform) => {
    const url = proxyUrl(network.proxies[platform]);
    if (url !== undefined) backends[platform] = url;
  });
  const block: NetworkYaml = {};
  if (network.kill_switch) block.kill_switch = true;
  if (Object.keys(backends).length > 0) block.backends = backends;
  return Object.keys(block).length > 0 ? block : undefined;
};

// One url from an existing config.yaml back into the form fields.
export const proxyFromUrl = (
  platform: NetworkPlatform,
  url: string
): ProxyField => {
  const field = applyAddressInput(platform, newProxyField(), url.trim());
  if (splitAddress(field.address).host.toLowerCase() === HOST_GATEWAY_NAME) {
    field.location = "host";
  }
  return field;
};
