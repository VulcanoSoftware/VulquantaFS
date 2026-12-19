import { Delete } from "@mui/icons-material";
import { Box, Checkbox, FormControlLabel, IconButton } from "@mui/material";
import { ConfigTextField } from "./ConfigTextField";

interface UserFieldProps {
  username: string;
  password: string;
  readonly: boolean;
  admin: boolean;
  onUsernameChange: (username: string) => void;
  onPasswordChange: (password: string) => void;
  onReadonlyChange: (readonly: boolean) => void;
  onAdminChange: (admin: boolean) => void;
  onDelete?: () => void;
  canDelete: boolean;
}

export function UserField({
  username,
  password,
  readonly,
  admin,
  onUsernameChange,
  onPasswordChange,
  onReadonlyChange,
  onAdminChange,
  onDelete,
  canDelete,
}: UserFieldProps) {
  return (
    <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", gap: 1, mb: 1 }}>
      <ConfigTextField
        label="Username"
        value={username}
        onChange={(e) => onUsernameChange(e.target.value)}
        style={{ flex: 1 }}
        required
      />
      <ConfigTextField
        label="Password"
        value={password}
        onChange={(e) => onPasswordChange(e.target.value)}
        style={{ flex: 1 }}
        required
      />
      <FormControlLabel
        label="Read-only"
        sx={{ mt: 0.25, whiteSpace: "nowrap" }}
        control={
          <Checkbox
            checked={readonly}
            onChange={(e) => {
              onReadonlyChange(e.target.checked);
              // A read-only user cannot be an administrator.
              if (e.target.checked && admin) onAdminChange(false);
            }}
            size="small"
          />
        }
      />
      <FormControlLabel
        label="Admin"
        sx={{ mt: 0.25, whiteSpace: "nowrap" }}
        control={
          <Checkbox
            checked={admin && !readonly}
            disabled={readonly}
            onChange={(e) => onAdminChange(e.target.checked)}
            size="small"
          />
        }
      />
      {canDelete && onDelete && (
        <IconButton
          color="error"
          onClick={onDelete}
          sx={{ mt: 0.5 }}
          size="small"
        >
          <Delete />
        </IconButton>
      )}
    </Box>
  );
}
