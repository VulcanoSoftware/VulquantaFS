import { Alert, Box, FormControlLabel, Switch, Typography } from "@mui/material";

const WORDS: [word: string, meaning: string][] = [
  ["Store", "one channel in Telegram or Discord where files are kept."],
  ["File system", "a main folder you see when you connect. Its files are in a store."],
  ["Mirror", "a second store that gets a copy of everything, in case you lose the first."],
  ["Metadata", "the list of your files and folders: what is called what, and where it is."],
  ["Bot", "a robot account that puts the files in the channel for you."],
  ["Token", "a long code that works as a password for a bot or a website. Never share one."],
  ["WebDAV and SFTP", "two ways to open your files from your computer or phone."],
  ["Container", "the closed box in which Docker runs the server on your computer."],
];

interface StartHereProps {
  showAll: boolean;
  onShowAllChange: (showAll: boolean) => void;
}

// What somebody who sees this page for the first time has to know.
export function StartHere({ showAll, onShowAllChange }: StartHereProps) {
  return (
    <Alert severity="info" sx={{ mb: 3, "& .MuiAlert-message": { width: "100%" } }}>
      <Typography variant="h6" component="h2" gutterBottom>
        New here? This is all you have to do
      </Typography>
      <Box component="ol" sx={{ m: 0, pl: 2.5, listStyle: "decimal" }}>
        <li>
          Under <b>Stores</b>, fill in the channel where your files will go.
        </li>
        <li>
          Under <b>Telegram</b> (or Discord), fill in the codes that give access
          to it.
        </li>
        <li>
          Under <b>VulquantaFS</b>, choose your own username and password.
        </li>
        <li>
          Download <b>config.yaml</b> and start the server with the command next
          to it.
        </li>
      </Box>
      <Typography variant="body2" sx={{ mt: 1 }}>
        Everything else already has a value that works. The label at each
        setting tells you what to do with it: <b>Needed</b> has to be right
        before the server works, <b>Your choice</b> depends on what you want,
        and <b>Fine as it is</b> you can skip. Nothing you fill in leaves your
        browser.
      </Typography>
      <Box component="details" sx={{ mt: 1 }}>
        <Box component="summary" sx={{ cursor: "pointer" }}>
          What do the words on this page mean?
        </Box>
        <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5, listStyle: "disc" }}>
          {WORDS.map(([word, meaning]) => (
            <li key={word}>
              <b>{word}</b>: {meaning}
            </li>
          ))}
        </Box>
      </Box>
      <FormControlLabel
        sx={{ mt: 1 }}
        control={
          <Switch
            checked={showAll}
            onChange={(e) => onShowAllChange(e.target.checked)}
          />
        }
        label="Show every explanation in full"
      />
    </Alert>
  );
}
