import { Delete } from "@mui/icons-material";
import {
  Box,
  Button,
  FormControl,
  InputLabel,
  MenuItem,
  Select,
} from "@mui/material";
import { Backend, StoreConfig } from "../types";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";

interface StoreFieldProps {
  store: StoreConfig;
  telegramEnabled: boolean;
  discordEnabled: boolean;
  onUpdate: (field: keyof StoreConfig, value: string) => void;
  onDelete?: () => void;
  nameErrors?: string[];
  channelErrors?: string[];
}

export function StoreField({
  store,
  telegramEnabled,
  discordEnabled,
  onUpdate,
  onDelete,
  nameErrors = [],
  channelErrors = [],
}: StoreFieldProps) {
  return (
    <Box sx={{ mb: 2, pb: 2, borderBottom: 1, borderColor: "divider" }}>
      <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}>
        <Explained id="storeName">
          <ConfigTextField
            label="Store Name"
            value={store.name}
            onChange={(e) => onUpdate("name", e.target.value)}
            required
            error={nameErrors.length > 0}
            helperText={nameErrors.join("; ")}
            width={200}
          />
        </Explained>
        <Explained id="storeBackend">
          <FormControl size="small" sx={{ minWidth: 150 }}>
            <InputLabel>Backend</InputLabel>
            <Select
              value={store.backend}
              label="Backend"
              onChange={(e) => onUpdate("backend", e.target.value as Backend)}
            >
              <MenuItem value="telegram" disabled={!telegramEnabled}>
                Telegram{telegramEnabled ? "" : " (enable the backend first)"}
              </MenuItem>
              <MenuItem value="discord" disabled={!discordEnabled}>
                Discord{discordEnabled ? "" : " (enable the backend first)"}
              </MenuItem>
            </Select>
          </FormControl>
        </Explained>
        <Explained id={store.backend === "discord" ? "storeChannelDiscord" : "storeChannelTelegram"}>
          <ConfigTextField
            label={store.backend === "discord" ? "Channel ID (numeric)" : "Channel ID"}
            value={store.channel}
            onChange={(e) => onUpdate("channel", e.target.value)}
            required
            error={channelErrors.length > 0}
            helperText={channelErrors.join("; ")}
            style={{ flex: 1 }}
          />
        </Explained>
        {onDelete && (
          <Button
            color="error"
            size="small"
            startIcon={<Delete />}
            onClick={onDelete}
          >
            Remove this store
          </Button>
        )}
      </Box>
    </Box>
  );
}
