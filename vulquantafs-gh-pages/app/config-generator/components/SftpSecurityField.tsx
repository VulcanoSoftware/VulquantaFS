import { Alert, Checkbox, FormControlLabel, Typography } from "@mui/material";
import {
  SFTP_RATE_LIMIT_FIELDS,
  SftpConfig,
  SftpRateLimitConfig,
  sftpSecurityError,
} from "../types";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";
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
      <Explained id="kexFallback">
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
      </Explained>
      <Explained id="kexAlgorithms">
        <ConfigTextField
          label="Key Exchange Algorithms (optional)"
          value={sftp.kex_algorithms}
          onChange={(e) => onChange({ ...sftp, kex_algorithms: e.target.value })}
          width={480}
        />
      </Explained>

      <Typography variant="subtitle1" sx={{ mt: 2 }}>
        Wrong passwords
      </Typography>
      <Explained id="rateLimit">
        <FormControlLabel
          label="Slow down and block password guessing"
          control={
            <Checkbox
              checked={limit.enabled}
              onChange={(e) => updateLimit({ enabled: e.target.checked })}
            />
          }
        />
      </Explained>
      {limit.enabled && (
        <>
          <FieldRow>
            {(Object.keys(LABELS) as (keyof typeof LABELS)[]).map((key) => (
              <Explained key={key} id={key}>
                <ConfigTextField
                  label={LABELS[key]}
                  type="number"
                  value={Number.isNaN(limit[key]) ? "" : limit[key]}
                  onChange={(e) =>
                    updateLimit({ [key]: parseFloat(e.target.value) })
                  }
                  width={230}
                />
              </Explained>
            ))}
          </FieldRow>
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
