# Sandboxed desktop (optional)

Jarvis can do web tasks that don't need your logins in a separate Linux desktop, running in Docker, instead of on
your own screen. It uses [Cua](https://github.com/trycua/cua). Without it, everything else still works.

You need Docker, and the `cua` command (I used version 0.31.22 on Python 3.12). Create a sandbox named `jarvis-desk`:

```sh
cua sb create linux --name jarvis-desk --browser
```

Then add it to Claude Code under the name `cua-desk`, which is the name Jarvis looks for:

```sh
claude mcp add --scope user cua-desk -- "$(command -v cua)" mcp --sandbox jarvis-desk \
  --permissions sandbox:all,sandbox:browser,computer:all,spaces:call_tool,spaces:list_tools,spaces:list_spaces,spaces:space_bash
```

The permissions leave out Cua's cloud, sharing, keyvault and volume tools.

```sh
cua sb ls                       # status
cua sb restart jarvis-desk      # start again after a reboot
cua sb view jarvis-desk         # watch it in your browser
docker stop jarvis-desk         # stop it
claude mcp remove cua-desk -s user
```

Plain Docker is not a strong security boundary. Cua also supports gVisor: `cua runtime setup runsc`.
