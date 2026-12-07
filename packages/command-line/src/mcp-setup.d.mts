export const resources: { tasks: string; memory: string; context: string };
export const unifiedMcpPath: "/unified/mcp";
export type McpResource = keyof typeof resources;
export function setupFor(app: {key: string; private?: boolean}, resource: McpResource | "unified", origin: string): {
  url: string; config?: string; manifest?: string; add?: string[]; login?: string[]; chatCommand?: string;
};
