import { ExpandLess, ExpandMore } from "@mui/icons-material";
import { Box, Button, Chip, Link, Typography } from "@mui/material";
import { createContext, ReactNode, useContext, useId, useState } from "react";
import { PAGES_URL } from "../../lib/coordinates";
import { HELP, HelpId, HelpNeed } from "../help-texts";

// Whether every explanation is open, whatever was opened one by one.
export const ShowAllHelp = createContext(false);

const NEEDS: Record<
  HelpNeed,
  { label: string; color: "warning" | "info" | "default" }
> = {
  fill: { label: "Needed", color: "warning" },
  choose: { label: "Your choice", color: "info" },
  leave: { label: "Fine as it is", color: "default" },
};

// `literal` and **emphasis**; nothing else is marked up.
export function HelpLine({ text }: { text: string }) {
  return (
    <>
      {text.split(/(`[^`]+`|\*\*[^*]+\*\*)/).map((part, i) => {
        if (part.startsWith("`")) {
          return (
            <Box component="code" key={i} sx={{ overflowWrap: "anywhere" }}>
              {part.slice(1, -1)}
            </Box>
          );
        }
        if (part.startsWith("**")) return <b key={i}>{part.slice(2, -2)}</b>;
        return part;
      })}
    </>
  );
}

interface ExplainedProps {
  id: HelpId;
  // The control, or controls, this explains.
  children?: ReactNode;
}

// A setting with its explanation below it: one sentence at all times and the
// rest on request.
export function Explained({ id, children }: ExplainedProps) {
  const all = useContext(ShowAllHelp);
  const [opened, setOpened] = useState(false);
  const detailsId = useId();
  const help = HELP[id];
  const open = all || opened;
  const need = NEEDS[help.need];

  return (
    <Box data-help={id} sx={{ width: "100%", mb: 1 }}>
      {children}
      <Box sx={{ pl: 0.5, mt: 0.5 }}>
        <Typography variant="body2" color="text.secondary">
          <Chip
            component="span"
            size="small"
            variant="outlined"
            label={need.label}
            color={need.color}
            sx={{ height: 18, fontSize: "0.68rem", mr: 1 }}
          />
          <HelpLine text={help.short} />
        </Typography>
        {!all && (
          <Button
            size="small"
            onClick={() => setOpened(!opened)}
            aria-expanded={open}
            aria-controls={open ? detailsId : undefined}
            endIcon={open ? <ExpandLess /> : <ExpandMore />}
            sx={{ textTransform: "none", px: 0.5, py: 0 }}
          >
            {open ? "Show less" : "Explain more"}
          </Button>
        )}
        {open && (
          <Box
            id={detailsId}
            sx={{
              mt: 0.5,
              pl: 1.5,
              borderLeft: 2,
              borderColor: "divider",
              color: "text.secondary",
              typography: "body2",
              display: "flex",
              flexDirection: "column",
              gap: 1,
            }}
          >
            {help.steps && (
              <Box>
                <b>How to do it</b>
                <Box component="ol" sx={{ m: 0, pl: 2.5, listStyle: "decimal" }}>
                  {help.steps.map((step) => (
                    <li key={step}>
                      <HelpLine text={step} />
                    </li>
                  ))}
                </Box>
              </Box>
            )}
            {help.more?.map((line) => (
              <div key={line}>
                <HelpLine text={line} />
              </div>
            ))}
            {help.options && (
              <Box>
                <b>What you can choose</b>
                <Box component="ul" sx={{ m: 0, pl: 2.5, listStyle: "disc" }}>
                  {help.options.map(([name, meaning]) => (
                    <li key={name}>
                      <b>{name}</b>: <HelpLine text={meaning} />
                    </li>
                  ))}
                </Box>
              </Box>
            )}
            {help.example && (
              <div>
                <b>Example:</b> <HelpLine text={help.example} />
              </div>
            )}
            {help.standard && (
              <div>
                <b>Normally:</b> <HelpLine text={help.standard} />
              </div>
            )}
            {help.key && (
              <div>
                <b>In config.yaml:</b>{" "}
                <Box component="code" sx={{ overflowWrap: "anywhere" }}>
                  {help.key}
                </Box>
              </div>
            )}
            {help.docs && (
              <Link
                href={`${PAGES_URL}/docs/${help.docs}`}
                target="_blank"
                rel="noopener noreferrer"
              >
                Read more in the documentation
              </Link>
            )}
          </Box>
        )}
      </Box>
    </Box>
  );
}
