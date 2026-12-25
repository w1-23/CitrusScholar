#!/usr/bin/env node
// Build NSIS using the uninstaller extractor shipped with electron-builder 26.18.0.
const { createRequire } = require('node:module');
const fs = require('node:fs');
const path = require('node:path');

const app = path.resolve(__dirname, '../candidates/desktop-app');
const [preparedArg, outputArg, label] = process.argv.slice(2);
if (!preparedArg || !outputArg || !/^rc[1-9][0-9]*$/.test(label ?? '')) {
  throw new Error('Usage: build-windows-installer.cjs <win-unpacked> <new-output-dir> <rcN>');
}
const prepared = fs.realpathSync(preparedArg);
const output = path.resolve(outputArg);
if (fs.existsSync(output) || !fs.statSync(path.join(prepared, 'resources/app.asar')).isFile()) {
  throw new Error('Expected a packaged Windows app and a new output directory');
}
const appRequire = createRequire(path.join(app, 'package.json'));
if (appRequire('electron-builder/package.json').version !== '26.18.0') {
  throw new Error('Verify the NSIS extractor before changing electron-builder versions');
}
const { build, Platform, Arch } = appRequire('electron-builder');
const artifact = `Desktop-Accounts-${label.toUpperCase()}-Windows-x64-Setup.exe`;
if (process.platform !== 'win32') {
  const { WineVmManager } = appRequire('app-builder-lib/out/vm/WineVm.js');
  const { UninstallerReader } = appRequire('app-builder-lib/out/targets/nsis/nsisUtil.js');
  const original = WineVmManager.prototype.exec;
  WineVmManager.prototype.exec = async function (file, args, ...rest) {
    if (path.resolve(file) !== path.join(output, artifact) || args?.length) return original.call(this, file, args, ...rest);
    // The preliminary NSIS image contains the uninstaller. Extract it directly as the macOS builder does.
    const destination = path.join(output, `${path.basename(file, 'exe')}__uninstaller.exe`);
    await UninstallerReader.exec(file, destination);
    const data = fs.readFileSync(destination);
    if (data.length < 10_000 || data.toString('ascii', 0, 2) !== 'MZ') throw new Error('Invalid NSIS uninstaller');
    return '';
  };
}
process.chdir(app);
build({ targets: Platform.WINDOWS.createTarget('nsis', Arch.x64), prepackaged: prepared, publish: 'never', config: {
  extends: './electron-builder.yml', directories: { output }, artifactName: artifact,
} }).then(files => {
  const installer = path.join(output, artifact);
  if (!files.includes(installer) || fs.statSync(installer).size < 10_000_000) throw new Error('NSIS build did not assemble a complete installer');
  console.log(installer);
}).catch(error => { console.error(error.message); process.exitCode = 1; });
