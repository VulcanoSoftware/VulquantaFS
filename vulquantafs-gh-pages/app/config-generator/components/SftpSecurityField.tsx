import { Alert, Checkbox, FormControlLabel, Typography } from "@mui/material";
import {
  SFTP_RATE_LIMIT_FIELDS,
  SftpConfig,
  SftpRateLimitConfig,
  sftpSecurityError,
} from "../types";
import { ConfigTextField } from "./ConfigTextField";
import { FieldRow } from "./FieldRow";

interface SftpSecurityFieldProps {
  sftp: SftpConfig;
  onChange: (sftp: SftpConfig) => void;
}

const LABELS: Record<keyof typeof SFTP_RATE_LIMIT_FIELDS, string> = {
  max_attempts_per_ip: "Wrong passwords per address",
  max_attempts_per_user: "Wrong passwords per username",
  initial_backoff_s: "First wait (seconds)",
  max_backoff_s: "Longest wait (seconds)",
  lockout_s: "Lockout (seconds)",
  forget_failures_after_s: "Forget after (seconds)",
};

export function SftpSecurityField({ sftp, onChange }: SftpSecurityFieldProps) {
  const limit = sftp.rate_limit;
  const updateLimit = (patch: Partial<SftpRateLimitConfig>) =>
    onChange({ ...sftp, rate_limit: { ...limit, ...patch } });
  const error = sftpSecurityError(sftp);

  return (
    <>
      <Typography variant="subtitle1" sx={{ mt: 2 }}>
        Key exchange
      </Typography>
      <Typography variant="body2" color="text.secondary">
        Post-quantum algorithms are offered first, so a connection recorded
        today cannot be decrypted by a later quantum computer. Clients that do
        not know them (older than OpenSSH 9.0, and several apps) need the
        fallback.
      </Typography>
      <FormControlLabel
        label="Also allow clients without post-quantum key exchange"
        control={
          <Checkbox
            checked={sftp.classical_kex_fallback}
            onChange={(e) =>
              onChange({ ...sftp, classical_kex_fallback: e.target.checked })
            }
          />
        }
      />
      <ConfigTextField
        label="Key Exchange Algorithms (optional)"
        value={sftp.kex_algorithms}
        onChange={(e) => onChange({ ...sftp, kex_algorithms: e.target.value })}
        helperText="Separated by commas, in order. Empty: all recommended ones."
        width={480}
      />

      <Typography variant="subtitle1" sx={{ mt: 2 }}>
        Wrong passwords
      </Typography>
      <FormControlLabel
        label="Slow down and block password guessing"
        control={
          <Checkbox
            checked={limit.enabled}
            onChange={(e) => updateLimit({ enabled: e.target.checked })}
          />
        }
      />
      {limit.enabled && (
        <>
          <FieldRow>
            {(Object.keys(LABELS) as (keyof typeof LABELS)[]).map((key) => (
              <ConfigTextField
                key={key}
                label={LABELS[key]}
                type="number"
                value={Number.isNaN(limit[key]) ? "" : limit[key]}
                onChange={(e) =>
                  updateLimit({ [key]: parseFloat(e.target.value) })
                }
                width={230}
              />
            ))}
          </FieldRow>
          <Typography variant="body2" color="text.secondary">
            Every wrong password doubles the wait before the next attempt. At
            the number above, the address or the username is refused for the
            lockout; 0 switches that count off. Somebody who logged in from an
            address before is not locked out there by strangers guessing at the
            username. If every client seems to come from one address, as
            with Docker Desktop, set the number per address to 0.
          </Typography>
        </>
      )}
      {error && (
        <Alert severity="error" sx={{ mt: 1 }}>
          {error}
        </Alert>
      )}
    </>
  );
}
