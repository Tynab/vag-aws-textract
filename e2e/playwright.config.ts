import { defineConfig, devices } from "@playwright/test";

// Expects the web app on E2E_BASE_URL, talking to `python -m tests.e2e_server`
// (the API with AWS, OpenAI and Pinecone faked). See README.md.
export default defineConfig({
  testDir: "./tests",
  timeout: 90_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://127.0.0.1:3000",
    locale: "vi-VN",
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
