import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import autoprefixer from "autoprefixer";
import browserslistToEsbuild from "browserslist-to-esbuild";
import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";

const configDirectory = new URL(".", import.meta.url);

function getCommitHash()
{
	let revision = process.env.BUILD_COMMIT || process.env.GITHUB_SHA;
	if (!revision)
	{
		try
		{
			revision = execFileSync("git", ["rev-parse", "HEAD"], {
				cwd: configDirectory, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], timeout: 2000,
			}).trim();
		}
		catch { return ""; }
	}
	if (!/^[\da-f]{7,64}$/i.test(revision)) throw new Error("BUILD_COMMIT/GITHUB_SHA must be a Git commit hash");
	return revision.slice(0, 7).toLowerCase();
}

const builtAt = new Date().toISOString();
const revision = getCommitHash();
const buildVersion = `${builtAt.slice(0, 10).replaceAll("-", ".")}.${builtAt.slice(11, 16).replaceAll(":", "")}${revision ? `+${revision}` : ""}`;

// The same tested artifact may be published on both hosts. Every fresh build
// needs its own URLs, including public files that Vite does not fingerprint.
const assetBase = process.env.NODE_ENV == "production" ? `/build/${randomBytes(8).toString("hex")}/` : "/";

export default defineConfig({
	base: assetBase,
	plugins: [react()],
	define: { "import.meta.env.VITE_BUILD_VERSION": JSON.stringify(buildVersion) },
	css: { postcss: { plugins: [autoprefixer()] } },
	server: {
		proxy: { "/api": "http://127.0.0.1:5001" },
		fs: { allow: [fileURLToPath(configDirectory), fileURLToPath(new URL("../backend/resources/fonts/", configDirectory))] },
	},
	build: {
		outDir: "build",
		assetsDir: "static",
		target: browserslistToEsbuild(undefined, { env: "production" }),
	},
	test: {
		environment: "jsdom",
		maxWorkers: 2,
	},
});
