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
} from "../types";
import { ConfigTextField } from "./ConfigTextField";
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
  const hostMissing = value.enabled && value.host.trim() === "";
  const loopback = /^(localhost|127(\.\d{1,3}){3}|::1|\[::1\])$/i.test(
    value.host.trim()
  );

  return (
    <Box sx={{ mb: 2 }}>
      <FormControlLabel
        label={`Route ${label} through a proxy`}
        control={
          <Checkbox
            checked={value.enabled}
            onChange={(e) => set("enabled", e.target.checked)}
          />
        }
      />
      {value.enabled && (
        <>
          <FieldRow>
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
            <ConfigTextField
              label="Host"
              value={value.host}
              onChange={(e) => set("host", e.target.value)}
              error={hostMissing}
              helperText={
                hostMissing
                  ? "Required"
                  : loopback
                    ? "In Docker this is the container itself; for a proxy on the host use host.docker.internal"
                    : undefined
              }
              width={240}
            />
            <ConfigTextField
              label="Port"
              type="number"
              value={value.port}
              onChange={(e) => set("port", Number(e.target.value))}
              error={portInvalid}
              helperText={portInvalid ? "1 - 65535" : undefined}
              width={110}
            />
          </FieldRow>
          <FieldRow>
            <ConfigTextField
              label="Username (optional)"
              value={value.username}
              onChange={(e) => set("username", e.target.value)}
              width={240}
            />
            <PasswordField
              label="Password (optional)"
              value={value.password}
              onChange={(v) => set("password", v)}
              width={240}
            />
          </FieldRow>
          <FormControlLabel
            label="Kill switch: refuse to start when this proxy is unreachable"
            control={
              <Checkbox
                checked={value.kill_switch}
                onChange={(e) => set("kill_switch", e.target.checked)}
              />
            }
          />
          <Typography variant="caption" color="text.secondary" display="block">
            {value.kill_switch
              ? "Startup fails rather than connecting directly."
              : "If the proxy is unreachable at startup, this service connects directly (a warning is logged)."}
          </Typography>
        </>
      )}
    </Box>
  );
}
