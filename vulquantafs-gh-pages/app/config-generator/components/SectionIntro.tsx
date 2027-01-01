import { Typography } from "@mui/material";
import { ReactNode } from "react";

// What a section of the form is for, and who can skip it.
export function SectionIntro({ children }: { children: ReactNode }) {
  return (
    <Typography variant="body1" color="text.secondary" sx={{ mb: 1 }}>
      {children}
    </Typography>
  );
}
