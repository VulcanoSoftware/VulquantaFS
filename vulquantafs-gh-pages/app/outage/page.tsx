"use client";

import { Alert, Box, Button, Chip, Container, Typography } from "@mui/material";
import { useRef, useState } from "react";
import { ConfigTextField } from "../config-generator/components/ConfigTextField";

type Service = {
  service: string;
  status: string;
  message?: string | null;
  eta?: string | null;
  updated_at?: string | null;
  scheduled?: {
    status: string;
    message?: string | null;
    starts_at: string;
    eta?: string | null;
  } | null;
};

const COLORS: Record<string, "success" | "warning" | "error" | "info" | "default"> = {
  operational: "success",
  degraded: "warning",
  partial_outage: "warning",
  major_outage: "error",
  maintenance: "info",
};

// Reads the public status of a running server. Changing a status happens on
// the server's own /outage page, behind the administrator login.
export default function OutagePage() {
  const [server, setServer] = useState("");
  const [services, setServices] = useState<Service[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Only the latest request may write the result: an older, slower answer
  // for another server must not replace it.
  const latest = useRef<AbortController | null>(null);

  const base = server.trim().replace(/\/+$/, "");

  const load = async () => {
    latest.current?.abort();
    const controller = new AbortController();
    latest.current = controller;
    setError(null);
    setServices(null);
    try {
      const res = await fetch(`${base}/api/outage`, {
        signal: controller.signal,
      });
      if (!res.ok) throw new Error(`The server answered ${res.status}`);
      const data = await res.json();
      if (latest.current !== controller) return;
      setServices(Array.isArray(data.services) ? data.services : []);
    } catch (err) {
      if (latest.current !== controller) return;
      setError(
        `${err instanceof Error ? err.message : String(err)}. ` +
          "The server must be reachable from this browser and allow cross-origin reads."
      );
    }
  };

  return (
    <Container maxWidth="md" sx={{ py: 6 }}>
      <Typography variant="h4" component="h1" gutterBottom>
        Service status
      </Typography>
      <Typography color="text.secondary" sx={{ mb: 2 }}>
        Shows the status that a VulquantaFS server publishes for Telegram,
        Discord, GitHub and GitLab. An administrator sets these statuses for
        testing; on that server they also delay or fail its own calls to the
        service, as in a real outage.
      </Typography>
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", mb: 2 }}>
        <ConfigTextField
          label="Server URL"
          placeholder="https://files.example.com"
          value={server}
          onChange={(e) => setServer(e.target.value)}
          width={380}
        />
        <Button variant="contained" disabled={!/^https?:\/\//.test(base)} onClick={load}>
          Load status
        </Button>
        {/^https?:\/\//.test(base) && (
          <Button href={`${base}/outage`} target="_blank" rel="noopener noreferrer">
            Admin page
          </Button>
        )}
      </Box>
      {error && <Alert severity="error">{error}</Alert>}
      {services &&
        services.map((s) => (
          <Box key={s.service} sx={{ display: "flex", gap: 2, alignItems: "center", py: 1 }}>
            <Typography sx={{ width: 100, textTransform: "capitalize" }}>{s.service}</Typography>
            <Chip label={s.status.replace("_", " ")} color={COLORS[s.status] ?? "default"} />
            <Typography variant="body2" color="text.secondary">
              {[
                s.message,
                s.eta ? `back to operational at ${new Date(s.eta).toLocaleString()}` : null,
                s.scheduled
                  ? `scheduled: ${s.scheduled.status.replace("_", " ")} from ${new Date(s.scheduled.starts_at).toLocaleString()}` +
                    (s.scheduled.eta ? ` until ${new Date(s.scheduled.eta).toLocaleString()}` : "")
                  : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
          </Box>
        ))}
    </Container>
  );
}
