"use client";

import { useCallback, useEffect, useState } from "react";

// Public (read-only) simulated-status viewer (issue #30, section 7.5).
// Administration happens on the server's own /outage/page; this static
// page only displays the simulated statuses the manager API reports,
// clearly labelled as simulated. Point "API base" at a running
// VulquantaFS manager origin (default: same origin).

type ServiceStatus = {
  service: string;
  status: string;
  message: string;
  eta: string | null;
  updated_by: string;
  updated_at: number;
};

type OutageResponse = {
  simulated: boolean;
  services: Record<string, ServiceStatus>;
};

const API_BASE_KEY = "vulquantafs_api_base";

export default function OutagePage() {
  const [base, setBase] = useState("");
  const [draftBase, setDraftBase] = useState("");
  const [data, setData] = useState<OutageResponse | null>(null);
  const [error, setError] = useState("");

  const load = useCallback(async (apiBase: string) => {
    setError("");
    try {
      const response = await fetch(`${apiBase}/api/outage`, {
        credentials: "include",
      });
      if (!response.ok) {
        throw new Error(
          `Manager answered ${response.status}. Log in on the server first, or set the API base below.`
        );
      }
      setData((await response.json()) as OutageResponse);
    } catch (ex) {
      setData(null);
      setError(ex instanceof Error ? ex.message : String(ex));
    }
  }, []);

  useEffect(() => {
    const stored = window.localStorage.getItem(API_BASE_KEY) ?? "";
    setBase(stored);
    setDraftBase(stored);
    void load(stored);
  }, [load]);

  const saveBase = () => {
    const trimmed = draftBase.trim().replace(/\/$/, "");
    window.localStorage.setItem(API_BASE_KEY, trimmed);
    setBase(trimmed);
    void load(trimmed);
  };

  return (
    <main style={{ maxWidth: 860, margin: "2rem auto", padding: "0 1rem", fontFamily: "system-ui, sans-serif" }}>
      <h1>Service status</h1>
      <p>
        Simulated statuses set by VulquantaFS administrators for display
        purposes. They never reflect — or affect — the real Telegram,
        Discord, GitHub or GitLab services.
      </p>
      <p>
        <label>
          API base{" "}
          <input
            value={draftBase}
            onChange={(e) => setDraftBase(e.target.value)}
            placeholder="https://your-server.example"
            size={36}
          />
        </label>{" "}
        <button onClick={saveBase}>Load</button>{" "}
        <button onClick={() => void load(base)}>Refresh</button>
      </p>
      {error ? <p role="alert">{error}</p> : null}
      {data ? (
        <table cellPadding={6} style={{ borderCollapse: "collapse", width: "100%" }}>
          <thead>
            <tr>
              <th align="left">Service</th>
              <th align="left">Simulated status</th>
              <th align="left">Message</th>
              <th align="left">Estimated resolution</th>
            </tr>
          </thead>
          <tbody>
            {Object.values(data.services).map((service) => (
              <tr key={service.service}>
                <td style={{ textTransform: "capitalize" }}>{service.service}</td>
                <td>{service.status}</td>
                <td>{service.message || "—"}</td>
                <td>{service.eta ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
    </main>
  );
}
