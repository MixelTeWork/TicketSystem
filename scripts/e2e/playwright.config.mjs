import { defineConfig } from "@playwright/test";

export default defineConfig({
	testDir: ".",
	testMatch: "*.spec.mjs",
	testIgnore: ["**/source/**"],
	fullyParallel: false,
	workers: 1,
	retries: 0,
	forbidOnly: true,
	timeout: 60_000,
	globalTimeout: 15 * 60_000,
	expect: { timeout: 10_000 },
	outputDir: "/artifacts/browser-results",
	reporter: [["list"], ["json", { outputFile: "/artifacts/browser-report.json" }]],
	use: {
		browserName: "chromium",
		ignoreHTTPSErrors: false,
		baseURL: "https://admin.test",
		trace: "retain-on-failure",
		screenshot: "only-on-failure",
		viewport: { width: 1440, height: 1000 },
		launchOptions: { args: ["--ignore-certificate-errors-spki-list=" + process.env.E2E_CERT_SPKI] },
	},
});
