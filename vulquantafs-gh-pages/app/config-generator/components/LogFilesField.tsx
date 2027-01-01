import {
  Alert,
  Box,
  Checkbox,
  FormControlLabel,
  MenuItem,
  Typography,
} from "@mui/material";
import { ENGINE_LOG_FILES, ENGINE_LOG_MB, LogSettings, LogSplit } from "../log-container";
import { ConfigTextField } from "./ConfigTextField";

interface LogFilesFieldProps {
  enabled: boolean;
  onEnabledChange: (enabled: boolean) => void;
  log: LogSettings;
  onChange: (change: Partial<LogSettings>) => void;
  // Why the settings cannot be used; the log container is left out then.
  error: string | null;
}

// An emptied field is NaN, which logSettingsError refuses.
const toNumber = (text: string): number => (text.trim() === "" ? NaN : Number(text));
const toText = (value: number): string => (Number.isNaN(value) ? "" : String(value));

// Log files in a directory of their own, written by a second container.
export function LogFilesField({
  enabled,
  onEnabledChange,
  log,
  onChange,
  error,
}: LogFilesFieldProps) {
  return (
    <Box sx={{ mb: 2 }}>
      <FormControlLabel
        label="Keep log files in a directory of your choice"
        control={
          <Checkbox
            checked={enabled}
            onChange={(e) => onEnabledChange(e.target.checked)}
            size="small"
          />
        }
      />
      {enabled && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2, mt: 1 }}>
          <Typography variant="body2" color="text.secondary">
            Adds a small second container (Vector) that writes the output of the
            server to files. It reads that output through the Docker socket,
            which gives full access to Docker, so it has no network.
          </Typography>
          <ConfigTextField
            label="Directory for the log files"
            value={log.dir}
            onChange={(e) => onChange({ dir: e.target.value })}
            width="100%"
          />
          <FormControlLabel
            label="This is on a separate disk, such as a USB stick"
            control={
              <Checkbox
                checked={log.separateDisk}
                onChange={(e) => onChange({ separateDisk: e.target.checked })}
                size="small"
              />
            }
          />
          <Typography variant="body2" color="text.secondary">
            {log.separateDisk
              ? "Nothing is written while that disk is not connected, so the logs never end up on the disk of the system instead. Use a directory on the disk, not the place where it is mounted. VulquantaFS itself keeps running."
              : "The files are written to this directory whatever disk it is on."}
          </Typography>
          <ConfigTextField
            select
            label="Start a new file"
            value={log.split}
            onChange={(e) => onChange({ split: e.target.value as LogSplit })}
            width="100%"
          >
            <MenuItem value="hour">Every hour</MenuItem>
            <MenuItem value="day">Every day</MenuItem>
            <MenuItem value="month">Every month</MenuItem>
            <MenuItem value="never">Only when it is full</MenuItem>
          </ConfigTextField>
          <ConfigTextField
            label="Largest size of one file (MB)"
            type="number"
            value={toText(log.splitMb)}
            onChange={(e) => onChange({ splitMb: toNumber(e.target.value) })}
            width="100%"
          />
          <ConfigTextField
            select
            label="Compression of finished files"
            value={String(log.gzipLevel)}
            onChange={(e) => onChange({ gzipLevel: Number(e.target.value) })}
            width="100%"
          >
            <MenuItem value="0">None</MenuItem>
            <MenuItem value="1">gzip, fast</MenuItem>
            <MenuItem value="6">gzip, normal</MenuItem>
            <MenuItem value="9">gzip, smallest</MenuItem>
          </ConfigTextField>
          <ConfigTextField
            label="Keep for (days, 0 for no time limit)"
            type="number"
            value={toText(log.keepDays)}
            onChange={(e) => onChange({ keepDays: toNumber(e.target.value) })}
            width="100%"
          />
          <ConfigTextField
            label="Largest size of all files together (MB)"
            type="number"
            value={toText(log.maxTotalMb)}
            onChange={(e) => onChange({ maxTotalMb: toNumber(e.target.value) })}
            width="100%"
          />
          <Typography variant="body2" color="text.secondary">
            The oldest files are removed when this size is reached, also when
            they are not too old yet. Dates and times are in UTC.
          </Typography>
          {error && (
            <Alert severity="error">
              {error}. The log files are left out of the compose file until then.
            </Alert>
          )}
        </Box>
      )}
      <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
        Docker itself keeps at most {ENGINE_LOG_FILES} files of {ENGINE_LOG_MB} MB
        per container, whatever you choose here.
      </Typography>
    </Box>
  );
}
