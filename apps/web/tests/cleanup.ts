import { rmSync } from "node:fs";

export default function cleanup() {
  if (process.env.POROS_SMOKE_DIR) rmSync(process.env.POROS_SMOKE_DIR, { recursive: true, force: true });
}
