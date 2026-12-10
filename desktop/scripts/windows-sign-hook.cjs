const { sign } = require("@electron/windows-sign");
const windowsSignOptions = require("./windows-sign-options.cjs");

async function signWindowsFile(fileToSign) {
  await sign({
    files: [fileToSign],
    ...windowsSignOptions(),
  });
}

module.exports = signWindowsFile;
