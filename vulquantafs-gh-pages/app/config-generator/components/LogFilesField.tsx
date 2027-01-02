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
import { Explained } from "./Explained";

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
      <Explained id="logFiles">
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
      </Explained>
      {enabled && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2, mt: 1 }}>
          <Explained id="logDir">
            <ConfigTextField
              label="Directory for the log files"
              value={log.dir}
              onChange={(e) => onChange({ dir: e.target.value })}
              width="100%"
            />
          </Explained>
          <Explained id="logSeparateDisk">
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
          </Explained>
          <Explained id="logSplit">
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
          </Explained>
          <Explained id="logSplitMb">
            <ConfigTextField
              label="Largest size of one file (MB)"
              type="number"
              value={toText(log.splitMb)}
              onChange={(e) => onChange({ splitMb: toNumber(e.target.value) })}
              width="100%"
            />
          </Explained>
          <Explained id="logGzip">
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
          </Explained>
          <Explained id="logKeepDays">
            <ConfigTextField
              label="Keep for (days, 0 for no time limit)"
              type="number"
              value={toText(log.keepDays)}
              onChange={(e) => onChange({ keepDays: toNumber(e.target.value) })}
              width="100%"
            />
          </Explained>
          <Explained id="logMaxTotal">
            <ConfigTextField
              label="Largest size of all files together (MB)"
              type="number"
              value={toText(log.maxTotalMb)}
              onChange={(e) => onChange({ maxTotalMb: toNumber(e.target.value) })}
              width="100%"
            />
          </Explained>
          {error && (
            <Alert severity="error">
              {error}. The log files are left out of the compose file until then.
            </Alert>
          )}
        </Box>
      )}
      <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
        Docker also keeps the newest messages itself, but never more than{" "}
        {ENGINE_LOG_FILES * ENGINE_LOG_MB} MB per container. So it cannot fill your
        disk, whatever you choose here.
      </Typography>
    </Box>
  );
}
