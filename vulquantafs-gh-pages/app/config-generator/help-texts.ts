// The explanation of every setting of the config generator, in words that
// need no technical knowledge. ``components/Explained.tsx`` shows them:
// ``short`` is always visible, the rest opens with "Explain more".
//
// `Backticks` mark literal text and **stars** mark emphasis.

// How much attention a setting deserves.
//   fill:  nothing works until it is filled in
//   choose: worth a moment's thought
//   leave: the value that is there suits almost everybody
export type HelpNeed = "fill" | "choose" | "leave";

export interface HelpText {
  need: HelpNeed;
  short: string;
  more?: string[];
  // Every choice of a list, by the name it has in the list.
  options?: [name: string, meaning: string][];
  steps?: string[];
  example?: string;
  standard?: string;
  // Where the setting ends up in config.yaml.
  key?: string;
  // Page of the documentation, below /docs/.
  docs?: string;
}

const KNOWN = {
  // ---------------------------------------------------------------- stores
  storeName: {
    need: "fill",
    short: "A nickname you make up for this channel, so you can pick it from the lists further down.",
    more: [
      "Nobody else sees it. Use letters, digits, `-`, `_` and `.`, without spaces.",
      "You can change it later without losing files.",
    ],
    example: "`tg-main` for your main Telegram channel, `dc-backup` for a Discord channel with copies.",
    key: "stores",
  },
  storeBackend: {
    need: "choose",
    short: "The service this channel is on: Telegram or Discord.",
    more: [
      "A service that is grey in the list is switched off. Switch it on further down the page, under Telegram or Discord.",
    ],
    options: [
      ["Telegram", "The best choice for most people. Takes pieces of up to about 2 GB, so it is quick with large files."],
      ["Discord", "Takes small pieces only (10 to 100 MB), so large files become many messages. Useful for a second copy."],
    ],
    key: "stores.<name>.backend",
  },
  storeChannelTelegram: {
    need: "fill",
    short: "The number of the private Telegram channel where your files are kept.",
    steps: [
      "In Telegram, make a new channel and choose **Private**.",
      "Add your bot to the channel as an administrator. It has to be allowed to post, edit, delete and pin messages.",
      "Open the channel at web.telegram.org. The address in your browser ends in a number such as `-1001234567890`.",
      "Fill in that number **without** `-100` at the start: `1234567890`. If there is only a minus sign in front of it, leave that out.",
    ],
    more: [
      "A public channel can be given by its name, without the @. Be careful: everybody can open the files in a public channel.",
      "Does your config already work with another way of writing the number? Then leave it exactly as it is.",
    ],
    key: "stores.<name>.channel",
  },
  storeChannelDiscord: {
    need: "fill",
    short: "The number of the Discord channel where your files are kept.",
    steps: [
      "In Discord, open **User Settings**, then **Advanced**, and switch on **Developer Mode**.",
      "Right-click the channel and choose **Copy Channel ID**.",
      "Paste the number here.",
    ],
    more: [
      "Use a channel that is for this only, on a server of your own. Everybody who can read the channel can download what is in it.",
    ],
    example: "`123456789012345678`",
    key: "stores.<name>.channel",
  },

  // ---------------------------------------------------------- file systems
  fsName: {
    need: "fill",
    short: "The name of the folder you will see when you connect.",
    more: [
      "Each file system is one main folder. With one file system you see one main folder, with two you see two.",
      "Some characters are not allowed: / \\ : * ? \" < > |",
    ],
    example: "`photos`, `films` or simply `default`.",
    key: "filesystems",
  },
  fsPrimary: {
    need: "fill",
    short: "The channel your files go to first.",
    more: [
      "Pick one of the stores you named above. A store can be the main channel of one file system only.",
      "This is called the **primary** store. Extra copies in other channels are set under Mirrors, a bit further down.",
    ],
    key: "filesystems.<name>.primary",
  },
  metadataType: {
    need: "choose",
    short: "Where the list of your folders and files is kept. Without that list, the channel is a pile of loose messages.",
    more: [
      "This list is called the **metadata**. It holds the names and folders, not the files themselves.",
      "Do you have a lot of files, or copies in several channels? Then GitHub or GitLab is the better choice: the list then survives even when every channel is lost.",
    ],
    options: [
      ["Pinned Message", "The list is a pinned message in the channel itself. You need no GitHub or GitLab account, but it is best for small collections. Never delete that message, and do not pin anything else in that channel."],
      ["GitHub Repository", "The list is kept in a private project on github.com. Free, and it survives when you lose the channel."],
      ["GitLab Repository", "The same on gitlab.com, or on a GitLab server of your own. Its access tokens expire, but the server can renew them by itself."],
    ],
    standard: "Pinned Message",
    key: "filesystems.<name>.metadata.type",
    docs: "technical-users/",
  },
  metadataStore: {
    need: "leave",
    short: "In which channel the pinned message with the list is kept.",
    more: [
      "Normally that is the main channel. You can also choose one of the mirrors of this file system.",
      "A Discord channel only has room for a small list, because the list has to fit in one attachment.",
    ],
    standard: "the primary store",
    key: "filesystems.<name>.metadata.store",
  },
  githubRepo: {
    need: "fill",
    short: "The GitHub project in which the list is kept, written as owner/name.",
    steps: [
      "Log in to github.com and choose **New repository**.",
      "Give it a name, choose **Private** and tick **Add a README file**.",
      "Fill in your GitHub name, a slash and the name of the project.",
    ],
    more: ["Use a project for this only. The server writes in it all the time."],
    example: "`alice/my-file-list`",
    key: "filesystems.<name>.metadata.github_repo.repo",
  },
  githubBranch: {
    need: "choose",
    short: "The branch of the project to write to. New GitHub projects call it `main`.",
    more: [
      "A branch is a version line inside a project. Look at the button at the top left of the file list on the project's page: the name on it is the one you need.",
      "The form starts with `master`, the older name. Change it to `main` for a project you have just made.",
    ],
    key: "filesystems.<name>.metadata.github_repo.commit",
  },
  githubToken: {
    need: "fill",
    short: "A kind of password that lets the server write in this one GitHub project.",
    steps: [
      "Click **Get Token**.",
      "Choose an expiry date and note it: you have to make a new token before that day.",
      "Under **Repository access**, choose **Only select repositories** and pick your project.",
      "Under **Permissions**, set **Contents** to **Read and write**.",
      "Create the token and paste it here. GitHub shows it only once.",
    ],
    more: ["Never share it. Whoever has it can change your list of files."],
    example: "It starts with `github_pat_`.",
    key: "filesystems.<name>.metadata.github_repo.access_token",
  },
  metadataLayout: {
    need: "leave",
    short: "How the list is stored in the project: in many small files or in one large file.",
    options: [
      ["Mirrored tree (default)", "One small file per item, in the same folders as yours. A change only writes what changed, so it stays quick with many files."],
      ["Single JSON document", "One file with everything in it, written again at every change. Simple to look at or to back up, but slow when you have many files."],
    ],
    standard: "Mirrored tree",
    key: "filesystems.<name>.metadata.<type>.layout",
  },
  metadataFilePath: {
    need: "leave",
    short: "The name of that one file inside the project.",
    more: [
      "Only change it when the project already has a file with this name that is used for something else.",
    ],
    standard: "`metadata.json`",
    key: "filesystems.<name>.metadata.<type>.file_path",
  },
  squashHistory: {
    need: "leave",
    short: "Clears the history of old changes once there are more than this many. 0 keeps everything.",
    more: [
      "GitHub and GitLab remember every change ever made, so the project slowly grows. With a number here, the server now and then replaces the whole history by its current state.",
      "Your files and the current list stay as they are. You do lose the possibility to look up how the list was on an earlier day.",
    ],
    example: "`5000` when you add and remove files all day. `0` when you do not know.",
    standard: "0 (keep everything)",
    key: "filesystems.<name>.metadata.<type>.squash_history_max_commits",
  },
  gitlabRepo: {
    need: "fill",
    short: "The GitLab project in which the list is kept, written as group/name or as the number of the project.",
    steps: [
      "Log in to GitLab and choose **New project**, then **Create blank project**.",
      "Give it a name, choose **Private** and leave the README ticked.",
      "Fill in what comes after the address of GitLab on the project's page.",
    ],
    more: ["Use a project for this only. The server writes in it all the time."],
    example: "`alice/my-file-list`, or a number such as `12345678`.",
    key: "filesystems.<name>.metadata.gitlab_repo.repo",
  },
  gitlabBranch: {
    need: "choose",
    short: "The branch of the project to write to. New GitLab projects call it `main`.",
    more: [
      "A branch is a version line inside a project. Its name is at the top left of the file list on the project's page.",
      "The form starts with `master`, the older name. Change it to `main` for a project you have just made.",
      "In some projects the main branch is protected. The token then has to belong to somebody who may write to it, such as the owner.",
    ],
    key: "filesystems.<name>.metadata.gitlab_repo.branch",
  },
  gitlabToken: {
    need: "fill",
    short: "A kind of password that lets the server write in the GitLab project.",
    steps: [
      "Click **Get Token** and add a new token. On a GitLab server of your own, open the same page there.",
      "Choose an expiry date.",
      "Tick **api**. That also allows the server to renew the token.",
      "Create the token and paste it here. GitLab shows it only once.",
    ],
    more: ["Never share it. Use one token per server."],
    example: "It usually starts with `glpat-`.",
    key: "filesystems.<name>.metadata.gitlab_repo.access_token",
    docs: "technical-users/gitlab-tokens/",
  },
  tokenRotation: {
    need: "leave",
    short: "GitLab tokens stop working after a while. With this on, the server gets a new one in time, so you do not have to remember it.",
    more: [
      "**On:** the server asks GitLab for a new token before the old one expires. GitLab then switches the old one off at once. The new token is kept in the server's own folder, so never throw that folder away.",
      "**Off:** you make a new token yourself and put it in the config before the old one expires. If you forget, the server cannot reach GitLab any more.",
      "Do you put a new token in the config yourself? Then that one is used. Tokens without an expiry date are never replaced.",
      "Do you have several servers? Give each one its own token, otherwise they lock each other out.",
    ],
    standard: "on",
    key: "filesystems.<name>.metadata.gitlab_repo.token_rotation.enabled",
    docs: "technical-users/gitlab-tokens/",
  },
  renewDaysBefore: {
    need: "leave",
    short: "How many days before the last day the token is replaced.",
    more: [
      "More days give you more time when something goes wrong, such as a server that was switched off for a while.",
    ],
    example: "With 30, a token that ends on 31 December is replaced around 1 December.",
    standard: "30",
    key: "filesystems.<name>.metadata.gitlab_repo.token_rotation.renew_days_before",
  },
  tokenLifetime: {
    need: "leave",
    short: "How many days the new token works.",
    more: [
      "It must be more than the number of days it is replaced in advance. If your GitLab server allows less, you get a shorter time that it does allow.",
    ],
    standard: "365 (a year)",
    key: "filesystems.<name>.metadata.gitlab_repo.token_rotation.lifetime_days",
  },
  gitlabUrl: {
    need: "leave",
    short: "The address of GitLab. Only change it when you use a GitLab server of your own.",
    example: "`https://gitlab.example.com`",
    standard: "`https://gitlab.com`",
    key: "filesystems.<name>.metadata.gitlab_repo.base_url",
  },
  blobFetch: {
    need: "leave",
    short: "How many parts of the list are fetched at once when the whole list is read.",
    more: [
      "Higher can be a bit faster with a very large list. Too high and GitLab tells the server to slow down.",
    ],
    standard: "8",
    key: "filesystems.<name>.metadata.gitlab_repo.blob_fetch_concurrency",
  },
  pushMode: {
    need: "leave",
    short: "Whether changes to the list are saved together or one by one.",
    options: [
      ["Coalesced (default)", "Changes that come shortly after each other are saved in one go. Deleting 500 files is then quick. If saving fails, the server tries again later."],
      ["Inline", "Every change is saved before the next one starts. Much slower, and an action fails when the list cannot be saved at that moment. Only for who wants to be certain at every single step."],
    ],
    standard: "Coalesced",
    key: "filesystems.<name>.metadata_push.mode",
  },
  pushWindow: {
    need: "leave",
    short: "How long the server waits for more changes before it saves them together, in thousandths of a second.",
    more: ["Longer means fewer writes, but a change takes a little longer. 0 saves at once."],
    example: "`300` is about a third of a second, `1000` is one second.",
    standard: "300",
    key: "filesystems.<name>.metadata_push.window_ms",
  },
  pushParallel: {
    need: "leave",
    short: "Only matters when you keep the list in more than one place.",
    more: [
      "**On:** all places are written at the same time, so you wait for the slowest one only.",
      "**Off:** they are written one after another, so you wait for all of them added up.",
    ],
    standard: "on",
    key: "filesystems.<name>.metadata_push.parallel_stores",
  },
  metadataMirrors: {
    need: "choose",
    short: "Extra copies of the list of files. If one place is lost or cannot be reached, the server goes on with another.",
    more: [
      "Every place has the complete list. One that was away for a while is updated when it returns.",
      "A good combination is a pinned message as the first place and a GitHub project as the copy, or the other way round. Each place can be used once.",
      "You do not need it to get started, and you can add it later.",
    ],
    key: "filesystems.<name>.metadata_mirrors",
    docs: "technical-users/redundancy-and-mirroring/",
  },
  mirrors: {
    need: "choose",
    short: "Extra channels that get a copy of every file. If you lose one channel, your files are still in the other.",
    more: [
      "Leave it empty to keep every file in one place only. That is fine to try things out, but a channel that is closed or deleted then takes your files with it.",
      "First add the second channel under Stores at the top of the page; it then appears in this list. You can choose more than one.",
      "Were there already files before you added a mirror? They are not copied by themselves. The documentation explains how to start that (it is called a **backfill**).",
    ],
    standard: "none",
    key: "filesystems.<name>.mirrors",
    docs: "technical-users/redundancy-and-mirroring/",
  },
  copyMode: {
    need: "leave",
    short: "How a file gets from the main channel to the mirrors.",
    options: [
      ["Auto (recommended)", "Telegram copies the file by itself where possible, which costs you no internet traffic. Where it cannot, such as to Discord, the server sends the file again."],
      ["Forward only", "Only the copying by Telegram itself. Works between two Telegram channels, and fails when **Restrict saving content** is on in the main channel."],
      ["Re-upload only", "The server always sends the file again. Costs more traffic and time, but the copy does not depend on Telegram's forwarding."],
    ],
    standard: "Auto",
    key: "filesystems.<name>.mode",
  },
  sync: {
    need: "choose",
    short: "When the copies for the mirrors are made: during the upload or afterwards.",
    more: [
      "The form picks a suitable choice by itself: Background as soon as a mirror needs the file sent again, and Inline otherwise.",
    ],
    options: [
      ["Inline (during the upload)", "Your upload is finished once the copies are made too. Safest, but you wait longer. Good between two Telegram channels."],
      ["Background queue", "Your upload is finished once the main channel has the file. The copies follow a little later. Good with Discord and with large files, because some programs give up when they wait too long."],
      ["Tee (every store at once)", "The file goes to the main channel and the mirrors at the same time. No waiting afterwards, but the upload is as slow as the slowest channel and uses more memory."],
    ],
    standard: "chosen for you",
    key: "filesystems.<name>.sync",
    docs: "technical-users/redundancy-and-mirroring/",
  },
  readParallel: {
    need: "leave",
    short: "Downloads one file from several channels at once, which can be faster.",
    more: [
      "**On:** a large download is cut into pieces, and every channel that has the file delivers a part of them. A fast channel delivers more than a slow one.",
      "**Off:** a download comes from one channel, and another one is only used when that fails.",
      "Small files gain nothing from it.",
    ],
    standard: "off",
    key: "filesystems.<name>.read_parallel",
    docs: "technical-users/cache-and-performance/",
  },
  readSources: {
    need: "leave",
    short: "Which channels help with those downloads. Leave it empty to use them all.",
    more: [
      "Discord limits how much you can ask of it. Leave a Discord channel out if large downloads make other things slow.",
    ],
    standard: "empty (all)",
    key: "filesystems.<name>.read_sources",
  },
  writeAck: {
    need: "choose",
    short: "When the server tells your program that an upload is finished.",
    options: [
      ["When the primary store has the file", "Finished means it really is in your channel. The safe choice."],
      ["When the local cache has the file (write-back)", "Finished means it is on the disk of the server; sending it to the channels happens afterwards. Uploading feels much faster, but if that disk breaks before the file is sent, the file is lost."],
    ],
    more: ["Cannot be used together with Strict or with Sync set to Tee."],
    standard: "When the primary store has the file",
    key: "filesystems.<name>.write_ack",
    docs: "technical-users/cache-and-performance/",
  },
  strict: {
    need: "leave",
    short: "Counts an upload as failed when a copy could not be made.",
    more: [
      "**On:** you can be certain that every finished upload is in all channels. The price: when a mirror cannot be reached, you cannot upload at all.",
      "**Off:** the upload succeeds and the missing copy is made later.",
      "Can only be switched on when Sync is set to Inline.",
    ],
    standard: "off",
    key: "filesystems.<name>.strict",
  },
  allowSharedStore: {
    need: "choose",
    short: "You chose a mirror that is already the main channel of another file system. Tick this if you meant to.",
    more: [
      "Files of both file systems then end up in the same channel. That works, but if you lose that channel it touches both of them. A channel of its own for the copies is clearer.",
    ],
    standard: "off",
    key: "filesystems.<name>.allow_shared_store",
  },

  // -------------------------------------------------------------- telegram
  telegramEnabled: {
    need: "choose",
    short: "Leave this on if you keep files in Telegram. Switch it off if you only use Discord.",
    standard: "on",
    key: "backends.telegram",
  },
  apiId: {
    need: "fill",
    short: "A number you get from Telegram for your own server.",
    steps: [
      "Click **Get API Keys** and log in with your phone number. Telegram sends the code to your Telegram app.",
      "Fill in the form with any title and short name, and choose **Desktop** as the platform.",
      "Copy the number next to **App api_id**.",
    ],
    example: "`12345678`",
    key: "backends.telegram.api_id",
  },
  apiHash: {
    need: "fill",
    short: "The secret code that belongs to that number. It is on the same page, next to App api_hash.",
    more: ["Never share it. It belongs to your Telegram account and cannot simply be replaced."],
    example: "32 characters, such as `0123456789abcdef0123456789abcdef`.",
    key: "backends.telegram.api_hash",
  },
  telegramLib: {
    need: "leave",
    short: "The piece of software inside the server that talks to Telegram. You will not notice much difference.",
    options: [
      ["Telethon", "The normal choice. Needed for the setting Connections Per Bot further down. A bot that cannot log in is left out, and the server goes on with the others."],
      ["Pyrogram", "An alternative for when Telethon gives you trouble. It only accepts a channel number without `-100` at the start."],
    ],
    standard: "Telethon",
    key: "backends.telegram.lib",
  },
  accountUpload: {
    need: "leave",
    short: "Only useful if you pay for Telegram Premium and have files larger than 2 GB.",
    more: [
      "**On:** the server also logs in with your own Telegram account. With Premium it can then send pieces of up to 4 GB instead of 2 GB. Smaller files still go through the bots.",
      "**Off:** larger files work just as well, they are only cut into more pieces.",
      "Your account has to be a member of the channel and be allowed to post. The first time you start the server, it asks for your phone number and a code.",
    ],
    standard: "off",
    key: "backends.telegram.account.used_to_upload",
  },
  accountPinned: {
    need: "choose",
    short: "Your config has your own Telegram account in it, only to find the pinned list of files. The bots can do that now.",
    more: [
      "**On:** nothing changes. The server keeps using your account for this.",
      "**Off:** the account leaves the config, unless one of the two settings above needs it. The server never asks for your phone number then.",
    ],
    key: "backends.telegram.account",
  },
  accountDownload: {
    need: "leave",
    short: "Downloads with your own Telegram account instead of the bots. There is no known advantage.",
    more: [
      "It is usually slower, because the work is no longer shared between your bots. The first time you start the server, it asks for your phone number and a code.",
    ],
    standard: "off",
    key: "backends.telegram.account.used_to_download",
  },
  telegramBots: {
    need: "fill",
    short: "A bot is a robot account that puts your files in the channel. You need at least one; several make it faster.",
    steps: [
      "Click **@BotFather**. That is the official Telegram account that makes bots.",
      "Send it `/newbot` and answer its two questions: a name, and a username that ends in `bot`.",
      "It answers with a token. Copy it and paste it here.",
      "Add the bot to **every** Telegram channel you use, as an administrator.",
    ],
    more: [
      "Telegram limits how much one bot can do. With two or three bots the work is shared. One is enough to start with.",
      "A token is a password: whoever has it controls the bot. Did it leak? Send `/revoke` to BotFather.",
      "Is **Restrict saving content** on in the channel? Then Telegram cannot make the copies for your mirrors itself, and the server sends those files again.",
    ],
    example: "`123456789:AAExampleExampleExampleExampleExampl`",
    key: "backends.telegram.bot.tokens",
  },

  // --------------------------------------------------------------- discord
  discordEnabled: {
    need: "choose",
    short: "Switch this on if you want to keep files, or copies of files, in a Discord channel.",
    standard: "off",
    key: "backends.discord",
  },
  discordBots: {
    need: "fill",
    short: "A bot is a robot account that puts your files in the channel. You need at least one.",
    steps: [
      "Open discord.com/developers/applications and choose **New Application**.",
      "On the page **Bot**, switch on **Message Content Intent**.",
      "On the same page choose **Reset Token**, copy the token and paste it here. Discord shows it only once.",
      "On the page **OAuth2**, tick **bot** in the URL generator, and then: View Channels, Send Messages, Manage Messages, Read Message History, Attach Files and Pin Messages.",
      "Open the link at the bottom of that page and add the bot to your own server.",
    ],
    more: [
      "A token is a password: whoever has it controls the bot. Did it leak? Use **Reset Token** again.",
      "Several bots share the work and can make it faster. Every bot needs access to every Discord channel you use.",
    ],
    key: "backends.discord.bot_tokens",
  },
  discordLimit: {
    need: "choose",
    short: "The largest attachment your Discord server accepts. Your files are cut into pieces of this size.",
    more: [
      "**Too high is a problem:** every upload then fails. Too low only means more messages. In doubt, choose 10 MB.",
      "The boost level is shown at the top of the channel list of your Discord server.",
    ],
    options: [
      ["10 MB (safe everywhere)", "Always works."],
      ["20 MB (unboosted server, since Aug 2026)", "For a normal server without boosts."],
      ["50 MB (boost level 2)", "Only when your server has at least boost level 2."],
      ["100 MB (boost level 3)", "Only when your server has boost level 3."],
    ],
    standard: "10 MB",
    key: "backends.discord.max_file_size_bytes",
  },
  discordDelete: {
    need: "choose",
    short: "What happens in Discord when you delete a file.",
    more: [
      "**On:** the messages with the file are deleted from the channel too. They cannot be brought back.",
      "**Off:** the file disappears from your folders, but its messages stay in the channel. Somebody with access to the channel can still download them.",
    ],
    standard: "off",
    key: "backends.discord.delete_messages_on_remove",
  },

  // ----------------------------------------------------- users and server
  users: {
    need: "fill",
    short: "The names and passwords with which you, and others, log in to your files. You make these up yourself.",
    more: [
      "**Change the example password.** Everybody can read it on this page.",
      "The password is stored in the config in a form that cannot be turned back (a **hash**). So write it down somewhere else, for example in a password manager. Your browser does this; the password is not sent anywhere.",
      "**Read-only:** this person can look and download, but not add, change or delete anything.",
      "**Admin:** this person may open the page `/outage` of your server, where you can imitate a failure of Telegram, Discord, GitHub or GitLab to test your setup. It gives no extra rights to files. A read-only user cannot be an admin.",
      "**Careful:** without any username, everybody who can reach the server can read all your files.",
    ],
    key: "vulquantafs.users",
    docs: "technical-users/sftp-security/",
  },
  jwtSecret: {
    need: "leave",
    short: "A secret code the server uses to recognise people who are already logged in. A good one has been made for you.",
    more: [
      "You never have to type it anywhere. Just leave it as it is and do not share it: whoever knows it can pretend to be one of your users.",
      "**Regenerate** makes a new one. Do that if it leaked. Programs that logged in through `/login` then have to do so again.",
    ],
    standard: "made at random for you",
    key: "vulquantafs.jwt.secret",
  },
  serverHost: {
    need: "leave",
    short: "From where the server can be reached. `0.0.0.0` means: from everywhere.",
    more: [
      "With Docker it has to stay `0.0.0.0`, or nobody can connect. Which devices can really reach it depends on your router and firewall.",
      "It is **not** the address you connect to. That is the address of the computer the server runs on.",
      "Without Docker, `127.0.0.1` makes it reachable from that same computer only.",
    ],
    standard: "`0.0.0.0`",
    key: "vulquantafs.server.host",
    docs: "technical-users/https/",
  },
  serverPort: {
    need: "leave",
    short: "The door number of the server: the number behind the colon in the address.",
    more: [
      "Only change it when another program on that computer already uses this number. Use a number from 1024 to 65535, and not the same one as SFTP.",
    ],
    example: "With 1900 you connect to `http://192.168.1.10:1900/webdav`.",
    standard: "1900",
    key: "vulquantafs.server.port",
  },

  // ------------------------------------------------------------------ sftp
  sftpEnabled: {
    need: "choose",
    short: "SFTP is a second way to reach the same files, next to WebDAV. Switch it on if your program asks for SFTP.",
    more: [
      "**WebDAV** is always on. Windows, macOS and many apps can open it as a network drive.",
      "**SFTP** is for programs such as FileZilla and WinSCP. Everything you send is encrypted by itself, which WebDAV only does with HTTPS in front of it.",
      "The users and passwords are the same.",
    ],
    standard: "off",
    key: "vulquantafs.sftp.enabled",
    docs: "users/connecting-clients/",
  },
  sftpHost: {
    need: "leave",
    short: "From where SFTP can be reached. `0.0.0.0` means: from everywhere.",
    more: [
      "With Docker it has to stay `0.0.0.0`. It is not the address you connect to; that is the address of the computer the server runs on.",
    ],
    standard: "`0.0.0.0`",
    key: "vulquantafs.sftp.host",
  },
  sftpPort: {
    need: "leave",
    short: "The door number for SFTP. You fill it in as the port in FileZilla or WinSCP.",
    more: [
      "It has to differ from the port of the server above. The usual number for SFTP, 22, is often taken already by the computer itself.",
    ],
    standard: "2222",
    key: "vulquantafs.sftp.port",
  },
  sftpHostKey: {
    need: "leave",
    short: "The file with the identity of your server, by which your program knows it is talking to the right one.",
    more: [
      "The server makes it the first time it starts, in its own folder. Keep it when you move to another computer: with a new one, every program warns you or refuses to connect.",
    ],
    standard: "`sftp_host_key`",
    key: "vulquantafs.sftp.host_key_file",
  },
  sftpBuffer: {
    need: "leave",
    short: "How much of an upload may wait in memory before the rest goes to the disk for a moment.",
    more: [
      "Some programs send parts of a file faster, or in another order, than they can be passed on. Those parts wait here.",
      "It counts for every upload at the same time. Lower it on a computer with little memory.",
    ],
    standard: "64 MB",
    key: "vulquantafs.sftp.upload_buffer_size_mb",
  },
  sftpKeysDir: {
    need: "leave",
    short: "Lets people log in with an SSH key instead of a password. Leave it empty if you do not know what that is.",
    steps: [
      "Fill in a name for a folder, for example `sftp_authorized_keys`.",
      "Make that folder in the data folder of the server (`VULQUANTAFS_DATA_DIR`). With the commands on this page that is the folder with config.yaml.",
      "Put a text file in it for every user, with exactly the username as its name and no extension.",
      "Put the **public** key in it, on one line. Several keys go on several lines.",
    ],
    more: ["The user also has to be in the list of users above. Passwords keep working next to keys."],
    standard: "empty (passwords only)",
    key: "vulquantafs.sftp.authorized_keys_dir",
    docs: "technical-users/sftp-security/",
  },
  kexFallback: {
    need: "leave",
    short: "Also lets in older programs that do not know the newest kind of encryption.",
    more: [
      "**Post-quantum** encryption also protects against somebody who records your connection today and cracks it years later with a quantum computer. The server offers the kinds that your installation supports, unless you leave them out of the list of methods below. The log says so when none is left.",
      "**On:** programs that do not know it can still connect, with encryption that is safe against the computers of today.",
      "**Off:** only programs that know it get in, such as OpenSSH 9.0 or newer. Many apps then cannot connect. First check in the log what your programs use.",
    ],
    standard: "on",
    key: "vulquantafs.sftp.classical_kex_fallback",
    docs: "technical-users/post-quantum/",
  },
  kexAlgorithms: {
    need: "leave",
    short: "For experts: exactly which encryption methods to offer at the start of a connection. Leave it empty.",
    more: [
      "Empty means that the server chooses the best ones. A list of your own, separated by commas, can only make fewer programs fit.",
    ],
    example: "`mlkem768x25519-sha256, sntrup761x25519-sha512`",
    standard: "empty",
    key: "vulquantafs.sftp.kex_algorithms",
    docs: "technical-users/sftp-security/",
  },
  rateLimit: {
    need: "leave",
    short: "Stops people, and robots, that try one password after another.",
    more: [
      "After every wrong password one has to wait longer before trying again. After too many, the door stays shut for a while. Your own typing mistake costs you a second or so.",
      "It works for SFTP only, not for WebDAV.",
    ],
    standard: "on",
    key: "vulquantafs.sftp.rate_limit",
    docs: "technical-users/sftp-security/",
  },
  max_attempts_per_ip: {
    need: "choose",
    short: "How many wrong passwords one internet address may try before it is refused. 0 means no limit.",
    more: [
      "**Set it to 0 if you use Docker Desktop** (Docker on Windows or a Mac). All visitors then seem to come from one address, and a stranger could lock everybody out.",
    ],
    standard: "20",
    key: "vulquantafs.sftp.rate_limit.max_attempts_per_ip",
  },
  max_attempts_per_user: {
    need: "leave",
    short: "How many wrong passwords may be tried for one username, from all addresses together. 0 means no limit.",
    more: [
      "If strangers use up the attempts for your name, you can still log in from a place where you logged in before, or with an SSH key.",
    ],
    standard: "10",
    key: "vulquantafs.sftp.rate_limit.max_attempts_per_user",
  },
  initial_backoff_s: {
    need: "leave",
    short: "How many seconds one has to wait after the first wrong password.",
    example: "With 1, the waits are 1, 2, 4, 8 seconds and so on.",
    standard: "1",
    key: "vulquantafs.sftp.rate_limit.initial_backoff_s",
  },
  max_backoff_s: {
    need: "leave",
    short: "The wait doubles every time, but never becomes longer than this many seconds.",
    standard: "30",
    key: "vulquantafs.sftp.rate_limit.max_backoff_s",
  },
  lockout_s: {
    need: "leave",
    short: "How many seconds an address or username is refused after too many wrong passwords.",
    more: ["During that time the right password is usually refused too. Restarting the server ends it."],
    example: "`900` is 15 minutes, `3600` is an hour.",
    standard: "900",
    key: "vulquantafs.sftp.rate_limit.lockout_s",
  },
  forget_failures_after_s: {
    need: "leave",
    short: "After how many seconds without mistakes the counting starts again from zero.",
    example: "`900` is 15 minutes.",
    standard: "900",
    key: "vulquantafs.sftp.rate_limit.forget_failures_after_s",
  },

  // ------------------------------------------------------------ encryption
  encryptionEnabled: {
    need: "choose",
    short: "Locks every file before it leaves your server, so Telegram and Discord cannot read what is in it.",
    more: [
      "**On:** in the channel there is only unreadable data. You notice nothing of it yourself: your own server unlocks the files when you open them.",
      "**Off:** everybody who gets into the channel can open the files, and so can the service itself.",
      "**The danger:** if you lose the passphrase or the salt file below, your files are gone for good. Nobody can get them back, including us.",
      "It works for new files. What was already in the channel stays readable as it is.",
    ],
    standard: "off",
    key: "vulquantafs.encryption.enabled",
    docs: "technical-users/encryption/",
  },
  passphraseSource: {
    need: "choose",
    short: "How you give the secret passphrase to the server.",
    more: [
      "A passphrase is a long password. Make it long and hard to guess, for example six random words, and keep it in a password manager.",
    ],
    options: [
      ["Environment Variable (recommended for containers)", "You keep it in a small separate file (`.env`) or give it when starting. Best with Docker. The command on the right is prepared for it."],
      ["File (recommended for systemd / LoadCredential=)", "You put it in a text file that only the server can read."],
      ["Inline string (NOT recommended outside development)", "It is in config.yaml itself, readable for anybody who sees that file. Only to try things out."],
    ],
    standard: "Environment Variable",
    key: "vulquantafs.encryption",
    docs: "technical-users/encryption/",
  },
  passphrase: {
    need: "fill",
    short: "The secret that locks and unlocks your files. It is readable in config.yaml, so only use this to try things out.",
    more: ["Never change it once you have files. Files that were locked with the old one can then no longer be opened."],
    key: "vulquantafs.encryption.passphrase",
  },
  passphraseEnv: {
    need: "leave",
    short: "The **name** under which the server looks for the passphrase. Do not fill in the passphrase itself here.",
    steps: [
      "With Docker Compose: make a file called `.env` next to docker-compose.yml.",
      "Put one line in it: this name, an = sign and your passphrase.",
    ],
    more: ["Never change the passphrase once you have files. Files that were locked with the old one can then no longer be opened."],
    example: "`VULQUANTAFS_MASTER_PASSPHRASE=six random words of your own`",
    standard: "`VULQUANTAFS_MASTER_PASSPHRASE`",
    key: "vulquantafs.encryption.passphrase_env",
  },
  passphraseFile: {
    need: "fill",
    short: "Where the text file with the passphrase is, seen from the data folder of the server.",
    more: [
      "The data folder is `VULQUANTAFS_DATA_DIR`. With the commands on this page that is the folder with config.yaml.",
      "Put nothing but the passphrase in that file. Make a safe copy of it somewhere else.",
      "Never change the passphrase once you have files. Files that were locked with the old one can then no longer be opened.",
    ],
    example: "`secrets/master.passphrase` is the file master.passphrase in the folder secrets.",
    key: "vulquantafs.encryption.passphrase_file",
  },
  masterSalt: {
    need: "leave",
    short: "The name of a small file you need, together with your passphrase, to open your files. **Make a copy of it.**",
    more: [
      "The server makes this file the first time it starts with encryption on, in its data folder (`VULQUANTAFS_DATA_DIR`). With the commands on this page that is the folder with config.yaml. It is not secret, but without it the passphrase alone is useless.",
      "After the first start, copy the file to another place, such as a USB stick or your password manager. Never replace it.",
    ],
    standard: "`master.salt`",
    key: "vulquantafs.encryption.master_salt_file",
  },
  chunkSize: {
    need: "leave",
    short: "The size of the blocks in which a file is locked. There is almost never a reason to change it.",
    more: [
      "Small blocks are good for jumping through a video, large blocks save a tiny bit of space. Files you already have keep their own block size and stay readable.",
    ],
    example: "`65536` is 64 KB. The largest value is `16777216` (16 MB).",
    standard: "65536",
    key: "vulquantafs.encryption.chunk_size",
  },
  encryptNames: {
    need: "choose",
    short: "Also hides the names of your files and folders in the channel, and in GitHub or GitLab.",
    more: [
      "**On:** instead of `holiday.mp4` the channel shows a name such as `TGFS1_a8f9c1…`. In your own folders you still see the normal names.",
      "**Off:** the contents are locked, but the names can be read.",
      "It only works for new uploads. Names already in the channel do not change, so decide before you start.",
    ],
    standard: "off",
    key: "vulquantafs.encryption.encrypt_names",
    docs: "technical-users/encryption/",
  },

  // ----------------------------------------------------------------- cache
  cacheEnabled: {
    need: "choose",
    short: "Keeps recently used files on the disk of the server, so they open faster the second time.",
    more: [
      "**On:** useful if you have mirrors, watch videos or open the same files often. It needs free disk space: by default up to 20 GB.",
      "**Off:** everything comes from Telegram or Discord every time. Fine for a small server with little disk space.",
      "You never lose files by emptying it, except uploads that still have to be sent when a file system answers as soon as the cache has the file. With encryption on, the copies on the disk are locked too.",
    ],
    standard: "off",
    key: "vulquantafs.cache.enabled",
    docs: "technical-users/cache-and-performance/",
  },
  cacheDir: {
    need: "leave",
    short: "The folder for these copies, seen from the data folder of the server.",
    more: ["The data folder is `VULQUANTAFS_DATA_DIR`. With the commands on this page that is the folder with config.yaml. Keep it there, so the copies are still there after a restart."],
    standard: "`cache`",
    key: "vulquantafs.cache.dir",
  },
  cacheBlock: {
    need: "leave",
    short: "How much is fetched and kept at once when you open a part of a file.",
    more: [
      "Larger is good for reading a file from start to end, smaller when programs jump around in a file. The smallest value is 64.",
    ],
    example: "`4096` is 4 MB.",
    standard: "4096",
    key: "vulquantafs.cache.block_kb",
  },
  cacheSize: {
    need: "choose",
    short: "How much disk space the copies may use together. When it is full, the copies you have not used for longest go first.",
    more: [
      "**0 means no limit**, which can fill the disk. Choose a number that fits your disk, and leave room for your largest upload on top of it.",
    ],
    example: "`20480` is 20 GB, `102400` is 100 GB.",
    standard: "20480 (20 GB)",
    key: "vulquantafs.cache.max_size_mb",
  },
  cacheFiles: {
    need: "leave",
    short: "How many files may be kept at most. 0 means: no limit, only the disk space counts.",
    standard: "0",
    key: "vulquantafs.cache.max_files",
  },
  cacheFileSize: {
    need: "leave",
    short: "Uploads larger than this are not kept on the disk as a whole. 0 means no limit.",
    more: [
      "This prevents one huge file from pushing everything else out. Parts of it that you read are still kept.",
    ],
    example: "`4096` is 4 GB.",
    standard: "4096",
    key: "vulquantafs.cache.max_file_size_mb",
  },
  cacheMinFree: {
    need: "leave",
    short: "How much space always stays free on the disk for other things.",
    more: [
      "A full disk can stop the server and other programs, so 0 (do not check) is not a good idea.",
    ],
    example: "`1024` is 1 GB.",
    standard: "1024",
    key: "vulquantafs.cache.min_free_mb",
  },
  cacheAge: {
    need: "leave",
    short: "Removes copies nobody has opened for this many hours. 0 means: only when space is needed.",
    example: "`24` is a day, `168` is a week.",
    standard: "0",
    key: "vulquantafs.cache.max_age_hours",
  },
  cacheFill: {
    need: "leave",
    short: "How full the cache may stay, as a percentage of the disk space above.",
    more: [
      "The server tidies up in the background down to this level, so there is room for the next upload. With 100 it only tidies up at the moment an upload needs the room.",
    ],
    standard: "90",
    key: "vulquantafs.cache.target_fill_percent",
  },
  cacheStage: {
    need: "leave",
    short: "Only matters with mirrors: the copies are made from the disk instead of downloading the file again.",
    more: [
      "**On:** saves internet traffic and time. **Off:** saves writing to the disk.",
    ],
    standard: "on",
    key: "vulquantafs.cache.stage_uploads",
  },
  cacheKeep: {
    need: "leave",
    short: "Keeps the copies so you can open the files faster later.",
    more: [
      "**Off:** the disk is only used for a moment, to make the copies for the mirrors. Opening a file does not get faster then.",
    ],
    standard: "on",
    key: "vulquantafs.cache.keep_for_reads",
  },

  // --------------------------------------------------------------- listing
  statInMetadata: {
    need: "choose",
    short: "Opens folders with thousands of files much faster, by keeping the size and date in the list of files.",
    more: [
      "**On:** good if you have folders with more than a few hundred files. The first time a folder is opened is still slow.",
      "**Off:** the server asks for the size and date of every file separately.",
      "Do several servers use the same channel? Then they all need a recent version, or wrong sizes are shown. And if your GitHub or GitLab project is public, others can see the sizes too.",
    ],
    standard: "off",
    key: "vulquantafs.listing.stat_in_metadata",
    docs: "technical-users/cache-and-performance/",
  },
  validateOnList: {
    need: "leave",
    short: "Checks, every time you open a folder, whether the files are still in the channel.",
    more: [
      "**On:** a file whose messages somebody deleted in Telegram or Discord shows up with a size of 0. So you notice.",
      "**Off:** folders open in about half the time. You only notice a missing file when you open it. Fine if nobody touches the channel by hand.",
    ],
    standard: "on",
    key: "vulquantafs.listing.validate_on_list",
  },
  messageCache: {
    need: "leave",
    short: "How many messages the server remembers per channel, so it does not have to ask for them again.",
    more: [
      "If you have a folder with more files than this number, make it larger than that folder. It costs little memory: 50,000 messages take a few tens of MB.",
    ],
    standard: "1024",
    key: "vulquantafs.listing.message_cache_size",
  },

  // --------------------------------------------------------------- proxies
  proxyEnabled: {
    need: "leave",
    short: "Sends the traffic to this service through another computer. Leave it off if you have no proxy.",
    more: [
      "A **proxy** is a computer in between. You need one when your provider, school or country blocks the service, or when you do not want to show your own address.",
      "You need an address and a port of an existing proxy. You do not have one? The documentation explains how to make a free one.",
    ],
    standard: "off",
    key: "network.proxies",
    docs: "technical-users/cloudflare-warp-proxy/",
  },
  proxyLocation: {
    need: "choose",
    short: "Is the proxy a program on the same computer as Docker, or is it somewhere else?",
    options: [
      ["In the container's network, or elsewhere by name or IP", "A proxy on another computer, a proxy you pay for, or a proxy in a container of its own."],
      ["On the Docker host (the machine running the container)", "A proxy program that runs on the same computer as Docker. The address is filled in for you. The proxy must also accept connections from Docker, not only from the computer itself."],
    ],
    key: "network.proxies.<service>.host",
    docs: "technical-users/proxies/",
  },
  proxyProtocol: {
    need: "choose",
    short: "The language the proxy speaks. Whoever runs the proxy can tell you which one to use.",
    options: [
      ["socks5h", "The best choice if the proxy says SOCKS5. It also looks up the addresses of websites, so your own provider does not see those."],
      ["socks5", "The same, but your own computer looks up the addresses."],
      ["socks4", "An old version, without a password."],
      ["http", "For a proxy that calls itself an HTTP proxy."],
      ["https", "An HTTP proxy with an encrypted connection to the proxy itself. Only for GitHub and GitLab."],
    ],
    standard: "socks5h",
    key: "network.proxies.<service>.protocol",
  },
  proxyHost: {
    need: "fill",
    short: "The address of the proxy: a name or a number.",
    more: [
      "With Docker, `localhost` and `127.0.0.1` mean the container itself and not your computer. Choose \"On the Docker host\" above for a proxy on your own computer.",
    ],
    example: "`proxy.example.com` or `192.168.1.20`",
    key: "network.proxies.<service>.host",
  },
  proxyPort: {
    need: "fill",
    short: "The door number of the proxy, which comes with its address.",
    example: "Often `1080` for SOCKS, and `3128` or `8080` for HTTP.",
    key: "network.proxies.<service>.port",
  },
  proxyUsername: {
    need: "choose",
    short: "Only if the proxy asks for a login. Otherwise leave it empty.",
    key: "network.proxies.<service>.username",
  },
  proxyPassword: {
    need: "choose",
    short: "The password that belongs to that username. It is readable in config.yaml, so do not share that file.",
    more: ["Cannot be used with socks4."],
    key: "network.proxies.<service>.password",
  },
  killSwitch: {
    need: "choose",
    short: "What happens when the proxy does not work at the moment the server starts.",
    more: [
      "**On:** the server does not start. Your own address is never shown by accident. Choose this if you use the proxy for your privacy.",
      "**Off:** the server connects without the proxy and writes a warning in the log. Choose this if being reachable matters more.",
      "If the proxy fails later, while the server is running, the server never goes around it.",
    ],
    standard: "on",
    key: "network.proxies.<service>.kill_switch",
    docs: "technical-users/proxies/",
  },

  // ------------------------------------------------------------- bandwidth
  uploadLimit: {
    need: "choose",
    short: "How much of your internet connection VulquantaFS may use to **send** files to Telegram and Discord.",
    more: [
      "Sending is where most home connections are slow. When it is completely full, everything else in the house gets slow too: video calls stutter and web pages take long to open. A limit leaves room.",
      "The limit is for all uploads together. Is there more than one place a file goes to (mirrors), then they share it.",
      "With a limit, a file takes longer to be stored. Below about 5 Mbps some programs may lose patience with large files.",
    ],
    options: [
      ["No limit", "VulquantaFS uses what it can get."],
      ["A fixed speed (Mbps)", "Never faster than the number you fill in. Choose this when you know how fast your connection is."],
      ["A share of the connection (%)", "A part of what the speed test measures. Is the connection slower or faster later on, then the limit moves along after the next test."],
    ],
    example: "Your provider promises 25 Mbps upload: choose a fixed speed of `20`, or a share of `80`. 20 Mbps is about 2.5 MB per second, so 1 GB takes almost 7 minutes.",
    standard: "No limit",
    key: "vulquantafs.bandwidth.upload_limit",
    docs: "technical-users/internet-speed/",
  },
  downloadLimit: {
    need: "choose",
    short: "How much of your internet connection VulquantaFS may use to **fetch** files from Telegram and Discord.",
    more: [
      "The limit is for all downloads together, also those VulquantaFS makes by itself, such as fetching a file to copy it to a mirror.",
      "Keep it above the speed of the videos you want to watch: a film in high quality needs 10 to 25 Mbps, and 4K up to 80.",
      "Files that go from VulquantaFS to your own computer or phone do not count: at home they do not use the internet connection.",
    ],
    options: [
      ["No limit", "VulquantaFS uses what it can get."],
      ["A fixed speed (Mbps)", "Never faster than the number you fill in."],
      ["A share of the connection (%)", "A part of what the speed test measures."],
    ],
    example: "A connection of 100 Mbps: a fixed speed of `80` always leaves 20 Mbps for the rest of the house.",
    standard: "No limit",
    key: "vulquantafs.bandwidth.download_limit",
    docs: "technical-users/internet-speed/",
  },
  speedtest: {
    need: "leave",
    short: "Measures how fast your internet connection is when the server starts, and shows it on the startup screen.",
    more: [
      "It takes about 10 seconds. During that time the connection is fully used, and the server waits with starting.",
      "The test loads and sends data at a public measuring server of Cloudflare, the company behind speed.cloudflare.com. They see your internet address, as with every website. Nothing about your files is sent.",
      "One test uses about 4 seconds of your full speed in both directions: roughly 60 MB on a connection of 100 Mbps, and never more than about 400 MB. Turn it off when you pay per GB.",
      "A limit in percent needs this test. Limits in Mbps work without it.",
    ],
    standard: "on",
    key: "vulquantafs.bandwidth.speedtest.enabled",
    docs: "technical-users/internet-speed/",
  },
  speedtestInterval: {
    need: "choose",
    short: "After how many hours the speed is measured again. `0` measures only when the server starts.",
    more: [
      "The speed of a connection goes up and down, for example in the evening when everybody is online. With a limit in percent, a new test makes the limit fit again. With limits in Mbps it changes nothing, and `0` is fine.",
      "More often is more precise, but every test fills the connection for a moment and uses data. A test waits while files are being transferred, for an hour at most.",
      "Parts of an hour are allowed: `0.5` is every half hour. The shortest is `0.25`.",
    ],
    example: "`12` is twice a day, `1` is every hour, `24` is once a day.",
    standard: "12",
    key: "vulquantafs.bandwidth.speedtest.interval_hours",
  },

  // ---------------------------------------------------------------- memory
  memoryEnabled: {
    need: "leave",
    short: "Lets new uploads wait for a moment when the server uses a lot of memory.",
    more: [
      "This is a gentle brake: nothing is stopped, and after at most 30 seconds the upload goes on anyway. Downloads never wait.",
      "The Docker panel on this page also has a memory limit. That one is hard: whoever goes over it is stopped. Make that one higher than this one.",
    ],
    standard: "off",
    key: "vulquantafs.memory",
    docs: "technical-users/resources-and-shutdown/",
  },
  memoryMax: {
    need: "choose",
    short: "From how much memory new uploads have to wait. At least 64.",
    example: "`1024` is 1 GB, `2048` is 2 GB. On a computer with 4 GB, `2048` is reasonable.",
    standard: "1024",
    key: "vulquantafs.memory.max_mb",
  },

  // -------------------------------------------------------------- transfer
  transferEnabled: {
    need: "leave",
    short: "Shows settings for the speed of Telegram. Leave this off unless something is too slow.",
    more: [
      "The server already uses values that work well. Higher is not always faster: Telegram makes you wait when you ask too much at once.",
      "Change one value at a time and try it out, so you know what helped. Adding a second or third bot often helps more than all of this.",
    ],
    standard: "off",
    key: "vulquantafs.transfer",
    docs: "technical-users/cache-and-performance/",
  },
  pieceSize: {
    need: "leave",
    short: "A download is cut into pieces of this size.",
    more: [
      "Larger pieces suit a fast connection, smaller ones start sooner. Together with the next setting it decides how much memory every download takes.",
    ],
    example: "`4096` is 4 MB.",
    standard: "4096",
    key: "vulquantafs.transfer.download_piece_size_kb",
  },
  piecesInFlight: {
    need: "leave",
    short: "How many of those pieces are fetched at the same time for one download.",
    more: ["More can make a large download faster, but takes more memory for everybody who is downloading."],
    example: "4 pieces of 4 MB take 16 MB of memory per download.",
    standard: "4",
    key: "vulquantafs.transfer.download_pieces_in_flight",
  },
  splitAbove: {
    need: "leave",
    short: "Only when more than this is asked for at once is the work shared between your bots and channels.",
    more: ["For something small, sharing takes more time than it saves."],
    standard: "10",
    key: "vulquantafs.transfer.parallel_download_threshold_mb",
  },
  connectionPool: {
    need: "leave",
    short: "How many connections with Telegram every bot opens.",
    more: [
      "Useful if you have only one bot: with 2 or 3 it can do several things at once. With several bots the work is already shared, so leave it at 1.",
      "Only works with Telethon.",
    ],
    standard: "1",
    key: "vulquantafs.transfer.connection_pool_size",
  },
  workersSmall: {
    need: "leave",
    short: "How many parts of a file smaller than 10 MB are sent at the same time.",
    more: ["Does the log mention `flood wait`? Then Telegram finds it too much: lower this number."],
    standard: "3",
    key: "vulquantafs.transfer.upload_workers_small",
  },
  workersBig: {
    need: "leave",
    short: "How many parts of a file larger than 10 MB are sent at the same time.",
    more: [
      "More can make uploading faster on a fast connection. Does the log mention `flood wait`? Then lower this number.",
    ],
    standard: "8",
    key: "vulquantafs.transfer.upload_workers_big",
  },
  partSize: {
    need: "leave",
    short: "The size of those parts. Telegram only accepts the sizes in the list.",
    options: [
      ["512", "The fastest: the fewest parts for the same file."],
      ["256", "Twice as many parts. Only worth trying on an unstable connection, because less is lost when a part fails."],
      ["128", "Four times as many parts. Slower."],
      ["64", "Eight times as many parts. The slowest, only for a very bad connection."],
    ],
    standard: "512",
    key: "vulquantafs.transfer.upload_part_size_kb",
  },
  teeBuffer: {
    need: "leave",
    short: "Only matters for a file system with Sync set to Tee: how much may wait in memory for a slow mirror.",
    more: [
      "When it is full, the upload waits until the mirror has caught up. Larger makes the upload smoother, but takes that much memory per mirror for every upload.",
      "Uploads over SFTP always use at most 1 MB.",
    ],
    standard: "64",
    key: "vulquantafs.transfer.tee_buffer_mb",
  },
  chunkCacheSize: {
    need: "leave",
    short: "How much of what was downloaded stays in memory. 0 switches it off.",
    more: [
      "Helps when a program reads the same piece again, such as jumping back in a video. It is faster than the local cache on the disk, but takes memory and is empty after a restart.",
    ],
    example: "`256` on a computer with memory to spare.",
    standard: "0 (off)",
    key: "vulquantafs.transfer.chunk_cache_mb",
  },
  chunkCacheBlock: {
    need: "leave",
    short: "The size of the blocks that are kept in memory.",
    more: [
      "Larger is good for reading a file from start to end. For a program that jumps around, smaller wastes less.",
    ],
    example: "`1024` is 1 MB.",
    standard: "1024",
    key: "vulquantafs.transfer.chunk_cache_block_kb",
  },
  chunkCacheReadahead: {
    need: "leave",
    short: "How many blocks are fetched in advance, because you will probably need them next. 0 switches it off.",
    more: [
      "Helps videos play without interruption. It does cost traffic for blocks you may never use. Only works when the setting for how much stays in memory is not 0.",
    ],
    standard: "2",
    key: "vulquantafs.transfer.chunk_cache_readahead",
  },

  // --------------------------------------------------------------- results
  yamlButtons: {
    need: "fill",
    short: "This is the result of the form. It changes along with everything you fill in.",
    options: [
      ["Download config.yaml", "Saves the file your server needs. It contains your secrets, so do not put it online and do not send it to anybody."],
      ["Copy to Clipboard", "The same text, to paste somewhere else."],
      ["Download redacted config", "A version without passwords and tokens. Use this one when you ask others for help."],
      ["Load Existing config.yaml", "Opens a config you made before, so you can change it here. The file stays in your browser and is not uploaded."],
    ],
  },

  // ---------------------------------------------------------------- docker
  composeImport: {
    need: "choose",
    short: "Do you already have a docker-compose.yml? Load it here, and you do not have to start over.",
    more: [
      "The folder, the memory limit and the settings of the log files appear in the fields below. Everything else in your file stays as it is, such as other containers, ports and networks.",
      "**Notes you wrote behind a `#` are not kept.** So keep a copy of your old file before you replace it.",
      "The file is read in your browser and is not sent anywhere. Passwords in it do show up in the new file on this page.",
      "Your config.yaml is a separate file. Load that one with the button above the example.",
    ],
  },
  composePorts: {
    need: "choose",
    short: "The server uses this port according to the form, but other devices cannot reach it with your file.",
    more: [
      "**Leave it off** if the server is behind Caddy or another program for HTTPS. The port is closed on purpose then.",
      "Did you choose another port in your config.yaml? Load that file as well, so the form knows.",
    ],
    standard: "off",
  },
  dockerVariant: {
    need: "choose",
    short: "Two ways to start the same server. Compose is the easiest to keep using.",
    options: [
      ["run", "One long command that you paste in a terminal. Quick to try out."],
      ["compose", "A small file (docker-compose.yml) in which everything is kept. After that you start with a short command. Needed if you want to keep log files."],
    ],
  },
  dockerEngine: {
    need: "choose",
    short: "The program on your computer that runs the server. Choose the one you have installed.",
    options: [
      ["Docker", "By far the most used. On Windows and a Mac it is called Docker Desktop. Choose this if you still have to install something."],
      ["Podman", "An alternative that you find on some Linux systems, such as Fedora."],
    ],
    standard: "Docker",
  },
  dockerRegistry: {
    need: "leave",
    short: "From which website the server is downloaded. Both have exactly the same.",
    options: [
      ["Docker Hub", "The usual place."],
      ["GHCR", "The one of GitHub. Choose it when Docker Hub does not work or says you have downloaded too much."],
      ["Your file", "Only there after you have loaded a compose file with another version. Keeps that version."],
    ],
    standard: "Docker Hub",
  },
  dockerPathStyle: {
    need: "choose",
    short: "The kind of computer the server will run on, because Windows writes folders differently.",
    options: [
      ["Unix", "Linux, a Mac, a Raspberry Pi and most NAS devices: `/home/alice/files`"],
      ["Windows", "Windows: `C:\\Users\\alice\\files`"],
    ],
    more: ["Changing this resets the folders below to an example."],
  },
  dockerDir: {
    need: "fill",
    short: "The folder on your computer for the server. Put the downloaded config.yaml in it.",
    more: [
      "The example contains the name `user`. Replace it with your own name on that computer, or choose another folder.",
      "The server also keeps its own files here: its logins, renewed tokens, and the salt file when you use encryption. **Make a copy of this folder now and then, and never delete it.**",
    ],
    example: "`/home/alice/.vulquantafs` or `C:\\Users\\alice\\.vulquantafs`",
  },
  dockerDetached: {
    need: "choose",
    short: "Keeps the server running after you close the window, and starts it again after a failure or a restart.",
    more: [
      "**Off:** you see what the server does, and it stops when you close the window. Use this the first time: if the server has to log in to your Telegram account, you can only type the code this way.",
      "**On:** for normal use, once it works. First remove the old one with `docker rm -f vulquantafs`. You see the messages with `docker logs vulquantafs`.",
    ],
    standard: "off",
  },
  dockerRoot: {
    need: "leave",
    short: "Gives the server full rights inside its container. Only needed when it cannot read or write its folder.",
    more: [
      "First leave it off. Switch it on if the messages of the server mention `permission denied`. It is safer without.",
    ],
    standard: "off",
  },
  dockerMemory: {
    need: "leave",
    short: "The most memory the server may use. Above that, Docker stops it instead of letting your whole computer get stuck.",
    more: [
      "Does the server stop by itself with code 137? Then it needed more: raise the number. Several very large files at once need the most.",
      "Does your computer have less memory than this? Then choose a lower value. Empty means no limit.",
      "Write a number with a letter behind it: `g` for GB and `m` for MB.",
    ],
    example: "`3g` is 3 GB, `512m` is half a GB.",
    standard: "3g",
  },
  memoryMonitor: {
    need: "leave",
    short: "Writes every minute how much memory the server uses. Only useful when you are looking for a problem.",
    more: [
      "From 1 GB it also writes what takes the most. You see it in the messages of the server.",
    ],
    standard: "off",
  },
  memoryTracing: {
    need: "leave",
    short: "Also writes which part of the program took the memory. Makes the server slower.",
    more: ["Only switch it on if somebody who helps you with a memory problem asks for it, and switch it off afterwards."],
    standard: "off",
  },
  logToFile: {
    need: "leave",
    short: "Saves everything the server says in a text file as well, in the folder from which you start it.",
    more: [
      "Handy to send to somebody who helps you. The file, `vulquantafslog.txt`, keeps growing, so do not leave this on for months. For that, choose compose: it can split and clean up log files.",
    ],
    standard: "off",
  },
  logFiles: {
    need: "choose",
    short: "Keeps what the server says in files, for example on a USB stick, so you can look back later.",
    more: [
      "**On:** a small second program (**Vector**) is started along with the server and writes the files. It starts with the same command.",
      "To read the messages, it gets access to Docker itself, which is a lot of power. That is why it gets no connection to the internet.",
      "**Off:** only the most recent messages are kept. You see them with `docker logs vulquantafs`.",
    ],
    standard: "off",
    docs: "technical-users/deployment/",
  },
  logDir: {
    need: "fill",
    short: "The folder where the log files go. Use the complete path.",
    more: [
      "For a USB stick, choose a folder **on** the stick and make it first. Only the place of the stick itself is not enough.",
    ],
    example: "`/mnt/usb/vulquantafs-logs` or `D:\\vulquantafs-logs`",
  },
  logSeparateDisk: {
    need: "choose",
    short: "Tick this if that folder is on a USB stick or another extra disk.",
    more: [
      "**On:** when the stick is not plugged in, nothing is written. Otherwise the logs would end up on the disk of your computer without you noticing. Your files stay reachable.",
      "**Off:** the files are always written to this folder. Choose this for an ordinary folder on your computer, or no logs are written at all.",
    ],
    standard: "on",
  },
  logSplit: {
    need: "choose",
    short: "How often a new file is started, so you can find a moment more easily.",
    options: [
      ["Every hour", "Many small files. For a busy server."],
      ["Every day", "One file per day, sometimes more. Suits most people."],
      ["Every month", "Few files. For a quiet server."],
      ["Only when it is full", "Only when the size below is reached."],
    ],
    more: ["A new file is also started as soon as the size below is reached. Times are in UTC, so a new day can start an hour or more earlier or later than yours."],
    standard: "Every day",
  },
  logSplitMb: {
    need: "leave",
    short: "When a file gets this large, the server goes on in a new one.",
    more: ["A file of more than 100 MB is hard to open in most programs. From 5 to 1024."],
    standard: "50",
  },
  logGzip: {
    need: "leave",
    short: "Makes files that are finished smaller, like a zip file. Text often shrinks to a tenth or less.",
    options: [
      ["None", "You can open every file directly, but they take the most space."],
      ["gzip, fast", "A bit larger, but takes the least work. For a very slow computer."],
      ["gzip, normal", "A good balance."],
      ["gzip, smallest", "Slightly smaller, but takes more work."],
    ],
    more: ["Finished files then end in `.gz`. Programs such as 7-Zip open them."],
    standard: "gzip, normal",
  },
  logKeepDays: {
    need: "choose",
    short: "How many days a log file is kept. 0 means: as long as there is room.",
    example: "`30` is a month, `365` is a year.",
    standard: "0",
  },
  logMaxTotal: {
    need: "choose",
    short: "How much space all log files may take together. Above that, the oldest ones are removed.",
    more: [
      "This always wins, even when a file is not old yet. That way the logs can never fill your disk. Choose less than the size of the USB stick.",
      "It has to be at least 8 times the size of one file.",
    ],
    example: "`10240` is 10 GB.",
    standard: "10240",
  },
} satisfies Record<string, HelpText>;

export type HelpId = keyof typeof KNOWN;

export const HELP: Record<HelpId, HelpText> = KNOWN;
