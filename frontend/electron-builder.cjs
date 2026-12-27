module.exports = {
  // Keep the installed app identity stable across upgrades.
  appId: 'dev.aio.agentplatform',
  productName: 'Agent Platform',
  directories: { app: '.desktop', output: 'release' },
  files: ['dist/**/*', 'main.mjs', 'preload.cjs', 'server-origin.mjs'],
  // Vite bundles every renderer dependency. The main process uses only Electron and Node.
  beforeBuild: () => false,
  icon: 'electron/icon.png',
  mac: { target: 'dmg', category: 'public.app-category.productivity' },
  win: { target: 'nsis' },
  linux: { target: 'AppImage', category: 'Office' },
};
