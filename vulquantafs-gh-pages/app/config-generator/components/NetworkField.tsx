import {
  Box,
  Checkbox,
  FormControlLabel,
  MenuItem,
  Typography,
} from "@mui/material";
import {
  PROXY_PROTOCOLS,
  ProxyEntry,
  ProxyProtocol,
  ProxyService,
  DOCKER_HOST_NAME,
  ProxyLocation,
} from "../types";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";
import { FieldRow } from "./FieldRow";
import { PasswordField } from "./PasswordField";

interface NetworkFieldProps {
  service: ProxyService;
  label: string;
  value: ProxyEntry;
  onChange: (value: ProxyEntry) => void;
}

export function NetworkField({
  service,
  label,
  value,
  onChange,
}: NetworkFieldProps) {
  const protocols = PROXY_PROTOCOLS[service];
  const set = <K extends keyof ProxyEntry>(key: K, v: ProxyEntry[K]) =>
    onChange({ ...value, [key]: v });
  const portInvalid =
    !Number.isInteger(value.port) || value.port < 1 || value.port > 65535;
  const onDockerHost = value.location === "docker_host";
  const hostMissing =
    value.enabled && !onDockerHost && value.host.trim() === "";
  const loopback = /^(localhost|127(\.\d{1,3}){3}|::1|\[::1\])$/i.test(
    value.host.trim()
  );

  return (
    <Box sx={{ mb: 2 }}>
      <Explained id="proxyEnabled">
        <FormControlLabel
          label={`Route ${label} through a proxy`}
          control={
            <Checkbox
              checked={value.enabled}
              onChange={(e) => set("enabled", e.target.checked)}
            />
          }
        />
      </Explained>
      {value.enabled && (
        <>
          <FieldRow>
            <Explained id="proxyLocation">
              <ConfigTextField
                select
                label="Where does the proxy run?"
                value={value.location}
                onChange={(e) => set("location", e.target.value as ProxyLocation)}
                width={400}
              >
                <MenuItem value="container">
                  In the container&apos;s network, or elsewhere by name or IP
                </MenuItem>
                <MenuItem value="docker_host">
                  On the Docker host (the machine running the container)
                </MenuItem>
              </ConfigTextField>
            </Explained>
          </FieldRow>
          {onDockerHost && (
            <Typography variant="caption" color="text.secondary" display="block" sx={{ mb: 1 }}>
              The address is filled in for you: <code>{DOCKER_HOST_NAME}</code>. In the settings of
              the proxy, allow connections from Docker: let it listen on <code>0.0.0.0</code> with a
              firewall in front of it, or on <code>172.17.0.1</code>. Only <code>127.0.0.1</code> is
              not enough.
            </Typography>
          )}
          <FieldRow>
            <Explained id="proxyProtocol">
              <ConfigTextField
                select
                label="Protocol"
                value={value.protocol}
                onChange={(e) => set("protocol", e.target.value as ProxyProtocol)}
                width={140}
              >
                {protocols.map((p) => (
                  <MenuItem key={p} value={p}>
                    {p}
                  </MenuItem>
                ))}
              </ConfigTextField>
            </Explained>
            <Explained id="proxyHost">
              <ConfigTextField
                label="Host"
                value={onDockerHost ? DOCKER_HOST_NAME : value.host}
                onChange={(e) => set("host", e.target.value)}
                disabled={onDockerHost}
                error={hostMissing}
                helperText={
                  hostMissing
                    ? "Required"
                    : !onDockerHost && loopback
                      ? "In Docker this is the container itself; for a proxy on the host choose \"On the Docker host\""
                      : undefined
                }
                width={240}
              />
            </Explained>
            <Explained id="proxyPort">
              <ConfigTextField
                label="Port"
                type="number"
                value={value.port}
                onChange={(e) => set("port", Number(e.target.value))}
                error={portInvalid}
                helperText={portInvalid ? "1 - 65535" : undefined}
                width={110}
              />
            </Explained>
          </FieldRow>
          <FieldRow>
            <Explained id="proxyUsername">
              <ConfigTextField
                label="Username (optional)"
                value={value.username}
                onChange={(e) => set("username", e.target.value)}
                width={240}
              />
            </Explained>
            <Explained id="proxyPassword">
              <PasswordField
                label="Password (optional)"
                value={value.password}
                onChange={(v) => set("password", v)}
                width={240}
              />
            </Explained>
          </FieldRow>
          <Explained id="killSwitch">
            <FormControlLabel
              label="Kill switch: refuse to start when this proxy is unreachable"
              control={
                <Checkbox
                  checked={value.kill_switch}
                  onChange={(e) => set("kill_switch", e.target.checked)}
                />
              }
            />
          </Explained>
        </>
      )}
    </Box>
  );
}
