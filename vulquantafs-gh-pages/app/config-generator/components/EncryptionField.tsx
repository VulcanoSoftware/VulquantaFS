import { Visibility, VisibilityOff } from "@mui/icons-material";
import {
  Alert,
  AlertTitle,
  Box,
  FormControl,
  FormControlLabel,
  IconButton,
  InputAdornment,
  InputLabel,
  MenuItem,
  Select,
  Switch,
  Typography,
} from "@mui/material";
import { useState } from "react";
import { ConfigTextField } from "./ConfigTextField";
import { Explained } from "./Explained";

export type PassphraseSource = "passphrase" | "passphrase_env" | "passphrase_file";

export interface EncryptionConfig {
  enabled: boolean;
  encrypt_names: boolean;
  passphrase_source: PassphraseSource;
  passphrase: string;
  passphrase_env: string;
  passphrase_file: string;
  master_salt_file: string;
  chunk_size: number;
}

interface EncryptionFieldProps {
  config: EncryptionConfig;
  onUpdate: <K extends keyof EncryptionConfig>(
    field: K,
    value: EncryptionConfig[K]
  ) => void;
}

export function EncryptionField({ config, onUpdate }: EncryptionFieldProps) {
  const [showPassphrase, setShowPassphrase] = useState(false);

  return (
    <Box>
      <Explained id="encryptionEnabled">
        <FormControlLabel
          control={
            <Switch
              checked={config.enabled}
              onChange={(e) => onUpdate("enabled", e.target.checked)}
            />
          }
          label="Encrypt my files"
        />
      </Explained>

      {config.enabled && (
        <Box sx={{ pl: 2, borderLeft: 2, borderColor: "divider" }}>
          <Alert severity="warning" sx={{ mb: 2 }}>
            <AlertTitle>Keep a copy of your passphrase and salt file</AlertTitle>
            If you lose one of the two, your files can never be opened again.
            Nobody can help you then. Keep the copies somewhere else than on
            the server.
          </Alert>

          <Typography variant="subtitle1" sx={{ mb: 1, fontWeight: 600 }}>
            Passphrase Source
          </Typography>

          <Explained id="passphraseSource">
            <FormControl size="small" fullWidth sx={{ mb: 2 }}>
              <InputLabel>Source Type</InputLabel>
              <Select
                value={config.passphrase_source}
                label="Source Type"
                onChange={(e) =>
                  onUpdate(
                    "passphrase_source",
                    e.target.value as PassphraseSource
                  )
                }
              >
                <MenuItem value="passphrase_env">
                  Environment Variable (recommended for containers)
                </MenuItem>
                <MenuItem value="passphrase_file">
                  File (recommended for systemd / LoadCredential=)
                </MenuItem>
                <MenuItem value="passphrase">
                  Inline string (NOT recommended outside development)
                </MenuItem>
              </Select>
            </FormControl>
          </Explained>

          {config.passphrase_source === "passphrase" && (
            <Box sx={{ mb: 2 }}>
              <Explained id="passphrase">
                <ConfigTextField
                  label="Passphrase"
                  value={config.passphrase}
                  onChange={(e) => onUpdate("passphrase", e.target.value)}
                  type={showPassphrase ? "text" : "password"}
                  fullWidth
                  required
                  InputProps={{
                    endAdornment: (
                      <InputAdornment position="end">
                        <IconButton
                          size="small"
                          onClick={() => setShowPassphrase(!showPassphrase)}
                          edge="end"
                        >
                          {showPassphrase ? <VisibilityOff /> : <Visibility />}
                        </IconButton>
                      </InputAdornment>
                    ),
                  }}
                />
              </Explained>
            </Box>
          )}

          {config.passphrase_source === "passphrase_env" && (
            <Box sx={{ mb: 2 }}>
              <Explained id="passphraseEnv">
                <ConfigTextField
                  label="Environment Variable Name"
                  value={config.passphrase_env}
                  onChange={(e) => onUpdate("passphrase_env", e.target.value)}
                  fullWidth
                  required
                />
              </Explained>
            </Box>
          )}

          {config.passphrase_source === "passphrase_file" && (
            <Box sx={{ mb: 2 }}>
              <Explained id="passphraseFile">
                <ConfigTextField
                  label="Passphrase File Path"
                  value={config.passphrase_file}
                  onChange={(e) => onUpdate("passphrase_file", e.target.value)}
                  fullWidth
                  required
                />
              </Explained>
            </Box>
          )}

          <Typography variant="subtitle1" sx={{ mt: 3, mb: 1, fontWeight: 600 }}>
            Master Salt
          </Typography>
          <Explained id="masterSalt">
            <ConfigTextField
              label="Master Salt File"
              value={config.master_salt_file}
              onChange={(e) => onUpdate("master_salt_file", e.target.value)}
              fullWidth
            />
          </Explained>

          <Typography variant="subtitle1" sx={{ mb: 1, fontWeight: 600 }}>
            Chunk Size
          </Typography>
          <Explained id="chunkSize">
            <ConfigTextField
              label="Chunk Size (bytes)"
              type="number"
              value={config.chunk_size}
              onChange={(e) =>
                onUpdate("chunk_size", parseInt(e.target.value) || 65536)
              }
              width={220}
            />
          </Explained>

          <Typography variant="subtitle1" sx={{ mt: 3, mb: 1, fontWeight: 600 }}>
            Filename Encryption (Optional)
          </Typography>
          <Explained id="encryptNames">
            <FormControlLabel
              control={
                <Switch
                  checked={config.encrypt_names}
                  onChange={(e) => onUpdate("encrypt_names", e.target.checked)}
                />
              }
              label="Also hide the names of files and folders"
            />
          </Explained>
          {config.encrypt_names && (
            <Alert severity="info" sx={{ mt: 1, mb: 2 }}>
              Only <b>new uploads</b> are affected. Files that were already in
              the channel keep their original Telegram document name -- enabling
              this later does not rewrite existing parts.
            </Alert>
          )}

          <Alert severity="info" sx={{ mt: 3 }}>
            <AlertTitle>For experts: how it works</AlertTitle>
            <Box component="ul" sx={{ pl: 2, m: 0 }}>
              <li>
                <b>Master key:</b> Argon2id(passphrase, master_salt) -- run once
                at startup (t=3, m=64 MiB, p=4).
              </li>
              <li>
                <b>Per-file key:</b> HKDF-SHA256(master_key, file_salt) -- a
                fresh 32-byte salt per file means leaking one file&apos;s key
                does not affect other files.
              </li>
              <li>
                <b>Cipher:</b> AES-256-GCM in independent chunks with
                deterministic nonces (file_salt[:4] || chunk_index).
              </li>
              <li>
                <b>Self-describing:</b> a 60-byte header (magic, version,
                algorithm, chunk size, file salt, MAC) is prepended to each
                file so it can be decrypted even if the VulquantaFS metadata is lost.
              </li>
              <li>
                <b>Legacy files:</b> plaintext files uploaded before encryption
                was enabled keep working -- they are detected by the missing
                magic and read transparently.
              </li>
            </Box>
          </Alert>
        </Box>
      )}
    </Box>
  );
}
