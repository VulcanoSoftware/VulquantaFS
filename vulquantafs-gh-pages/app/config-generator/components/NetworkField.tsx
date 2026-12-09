import { Box, Checkbox, FormControlLabel, Typography } from "@mui/material";
import type { BackendNetworkForm, ProxyService } from "../types";
import { ConfigTextField } from "./ConfigTextField";

interface NetworkFieldProps {
  service: ProxyService;
  value: BackendNetworkForm;
  disabled?: boolean;
  onChange: (value: BackendNetworkForm) => void;
}

// One service's outbound proxy (issue #30): a full proxy URL plus its
// kill switch. Empty URL means direct. HTTPS proxies are only valid for
// github/gitlab (the telegram/discord clients cannot open TLS to the
// proxy itself); the server validates this at startup.
export function NetworkField({ service, value, disabled, onChange }: NetworkFieldProps) {
  return (
    <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}>
      <ConfigTextField
        label={`${service} proxy URL`}
        placeholder="socks5h://user:pass@host:1080"
        value={value.proxy}
        disabled={disabled}
        onChange={(e) => onChange({ ...value, proxy: e.target.value })}
        style={{ flex: 2 }}
      />
      <FormControlLabel
        label="Kill switch"
        title="Refuse to start when this proxy is unreachable; traffic never falls back to direct"
        sx={{ mt: 0.25, whiteSpace: "nowrap" }}
        control={
          <Checkbox
            checked={value.kill_switch}
            disabled={disabled || !value.proxy.trim()}
            onChange={(e) => onChange({ ...value, kill_switch: e.target.checked })}
            size="small"
          />
        }
      />
      <Typography variant="caption" color="text.secondary" sx={{ flexBasis: "100%" }}>
        socks4 / socks5 / socks5h / http; https only for github/gitlab.
        Credentials stay in the generated config only.
      </Typography>
    </Box>
  );
}
