import {
  Alert,
  Checkbox,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Select,
} from "@mui/material";
import { useId } from "react";
import {
  BandwidthConfig,
  BandwidthLimit,
  BandwidthUnit,
  bandwidthLimitError,
  intervalError,
  percentWithoutTest,
} from "../types";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";
import { FieldRow } from "./FieldRow";

interface LimitFieldProps {
  label: string;
  // What the number starts at when a unit is chosen.
  start: Record<BandwidthUnit, number>;
  limit: BandwidthLimit;
  onChange: (limit: BandwidthLimit) => void;
}

function LimitField({ label, start, limit, onChange }: LimitFieldProps) {
  const id = useId();
  const error = bandwidthLimitError(limit);
  return (
    <FieldRow>
      <FormControl size="small" sx={{ width: 300 }}>
        <InputLabel id={id}>{label}</InputLabel>
        <Select
          labelId={id}
          label={label}
          value={limit.unit}
          onChange={(e) => {
            const unit = e.target.value as BandwidthUnit;
            onChange({ unit, value: start[unit] });
          }}
        >
          <MenuItem value="none">No limit</MenuItem>
          <MenuItem value="mbps">A fixed speed (Mbps)</MenuItem>
          <MenuItem value="percent">A share of the connection (%)</MenuItem>
        </Select>
      </FormControl>
      {limit.unit !== "none" && (
        <ConfigTextField
          label={limit.unit === "percent" ? "Percent" : "Mbps"}
          type="number"
          value={Number.isNaN(limit.value) ? "" : limit.value}
          onChange={(e) =>
            onChange({ ...limit, value: parseFloat(e.target.value) })
          }
          error={error !== null}
          helperText={error ?? undefined}
          width={200}
        />
      )}
    </FieldRow>
  );
}

interface BandwidthFieldProps {
  bandwidth: BandwidthConfig;
  onChange: (bandwidth: BandwidthConfig) => void;
}

export function BandwidthField({ bandwidth, onChange }: BandwidthFieldProps) {
  const error = intervalError(bandwidth.interval_hours);
  return (
    <>
      <Explained id="uploadLimit">
        <LimitField
          label="Maximum upload speed"
          start={{ none: 20, mbps: 20, percent: 80 }}
          limit={bandwidth.upload_limit}
          onChange={(upload_limit) => onChange({ ...bandwidth, upload_limit })}
        />
      </Explained>
      <Explained id="downloadLimit">
        <LimitField
          label="Maximum download speed"
          start={{ none: 80, mbps: 80, percent: 80 }}
          limit={bandwidth.download_limit}
          onChange={(download_limit) =>
            onChange({ ...bandwidth, download_limit })
          }
        />
      </Explained>
      <Explained id="speedtest">
        <FormControlLabel
          label="Measure the speed of the internet connection"
          control={
            <Checkbox
              checked={bandwidth.speedtest}
              onChange={(e) =>
                onChange({ ...bandwidth, speedtest: e.target.checked })
              }
            />
          }
        />
      </Explained>
      {percentWithoutTest(bandwidth) && (
        <Alert severity="error" sx={{ mb: 1 }}>
          A limit in percent needs the speed test. Turn the test on, or choose a
          fixed speed.
        </Alert>
      )}
      {bandwidth.speedtest && (
        <Explained id="speedtestInterval">
          <ConfigTextField
            label="Hours between two speed tests"
            type="number"
            value={
              Number.isNaN(bandwidth.interval_hours)
                ? ""
                : bandwidth.interval_hours
            }
            onChange={(e) =>
              onChange({
                ...bandwidth,
                interval_hours: parseFloat(e.target.value),
              })
            }
            error={error !== null}
            helperText={error ?? undefined}
            width={300}
          />
        </Explained>
      )}
    </>
  );
}
