import { Box } from "@mui/material";
import { ReactNode } from "react";

interface FieldRowProps {
  children: ReactNode;
  gap?: number;
  justifyContent?: string;
  alignItems?: string;
}

export function FieldRow({
  children,
  gap = 1,
  justifyContent,
  alignItems,
}: FieldRowProps) {
  return (
    <Box
      sx={{
        display: "flex",
        flexWrap: "wrap",
        gap,
        justifyContent,
        alignItems,
      }}
    >
      {children}
    </Box>
  );
}
