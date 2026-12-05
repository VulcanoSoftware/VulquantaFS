import {
  Box,
  Checkbox,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Select,
  Typography,
} from "@mui/material";
import {
  NETWORK_PLATFORMS,
  NetworkConfig,
  NetworkPlatform,
  ProxyField,
  ProxyLocation,
  ProxyProtocol,
  applyAddressInput,
  protocolsFor,
  proxyError,
} from "../network";
import { ConfigTextField } from "./ConfigTextField";
import { FieldRow } from "./FieldRow";

const LABELS: Record<NetworkPlatform, string> = {
  telegram: "Telegram",
  discord: "Discord",
  github: "GitHub",
  gitlab: "GitLab",
};

interface NetworkSectionProps {
  network: NetworkConfig;
  onChange: (network: NetworkConfig) => void;
}

export function NetworkSection({ network, onChange }: NetworkSectionProps) {
  const update = (platform: NetworkPlatform, field: ProxyField) =>
    onChange({
      ...network,
      proxies: { ...network.proxies, [platform]: field },
    });

  return (
    <>
      <Typography variant="body2" color="text.secondary">
        Reach a platform through a proxy of your own. A platform with a proxy
        is only ever reached through it; a platform left empty connects
        directly. With <code>socks5h</code> host names are resolved by the
        proxy, so DNS does not bypass it. Type a password as it is; it is
        encoded in the config for you.
      </Typography>
      {NETWORK_PLATFORMS.map((platform) => {
        const field = network.proxies[platform];
        const error = proxyError(platform, field);
        return (
          <Box key={platform}>
            <Typography variant="subtitle2" sx={{ mb: 1 }}>
              {LABELS[platform]} proxy
            </Typography>
            <FieldRow alignItems="flex-start">
              <FormControl size="small" sx={{ width: { xs: "100%", sm: 130 } }}>
                <InputLabel>Protocol</InputLabel>
                <Select
                  label="Protocol"
                  value={field.protocol}
                  onChange={(e) =>
                    update(platform, {
                      ...field,
                      protocol: e.target.value as ProxyProtocol,
                    })
                  }
                >
                  {protocolsFor(platform).map((protocol) => (
                    <MenuItem key={protocol} value={protocol}>
                      {protocol}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
              <FormControl size="small" sx={{ width: { xs: "100%", sm: 220 } }}>
                <InputLabel>Proxy runs on</InputLabel>
                <Select
                  label="Proxy runs on"
                  value={field.location}
                  onChange={(e) =>
                    update(platform, {
                      ...field,
                      location: e.target.value as ProxyLocation,
                    })
                  }
                >
                  <MenuItem value="container">Container / network</MenuItem>
                  <MenuItem value="host">Docker host</MenuItem>
                </Select>
              </FormControl>
              <ConfigTextField
                label={`${LABELS[platform]} proxy ip:port`}
                placeholder="empty = direct"
                value={field.address}
                onChange={(e) =>
                  update(
                    platform,
                    applyAddressInput(platform, field, e.target.value)
                  )
                }
                error={error !== undefined}
                helperText={error}
                width={300}
              />
            </FieldRow>
          </Box>
        );
      })}
      <FormControlLabel
        label="Kill switch: refuse to start while a configured proxy does not work"
        control={
          <Checkbox
            checked={network.kill_switch}
            onChange={(e) =>
              onChange({ ...network, kill_switch: e.target.checked })
            }
          />
        }
      />
      <Typography variant="body2" color="text.secondary">
        The kill switch is checked once, at startup. While running, a platform
        with a proxy never falls back to a direct connection, with or without
        it. &quot;Docker host&quot; turns a loopback address such as
        127.0.0.1 into <code>host.docker.internal</code>.
      </Typography>
    </>
  );
}
