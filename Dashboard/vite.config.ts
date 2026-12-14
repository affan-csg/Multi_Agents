import { realpathSync } from 'node:fs'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// On Windows, a shell whose working directory is spelled with a lower-case drive letter
// ("c:\dev\...", as some editors and agent shells start it) makes Vitest load its own runtime twice
// (once as "c:", once as "C:"). Every test file then fails at collection with
// "Cannot read properties of undefined (reading 'config')", on some runs and not others, depending
// on how the shell was started. Nothing in the tests or the app is wrong; start the run from the
// real spelling of the path. This only says so, because the failure happens before this file
// could change anything.
if (process.platform === 'win32') {
  try {
    const real = realpathSync.native(process.cwd())
    if (real !== process.cwd()) {
      console.warn(
        `\n[vite.config] The working directory is spelled "${process.cwd()}" but its real path is "${real}". ` +
          `Vitest fails with "Cannot read properties of undefined (reading 'config')" from the first spelling; ` +
          `run it from "${real}".\n`,
      )
    }
  } catch {
    // an unreadable working directory is reported by whatever needs it
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
})
