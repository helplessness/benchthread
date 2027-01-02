// Wrangler's yargs assumes a packaged Electron app has no script name.
// This child runs as Node with both executable and CLI in argv, like Node.
if (process.versions.electron && process.env.ELECTRON_RUN_AS_NODE === '1') {
  process.defaultApp = true;
}
