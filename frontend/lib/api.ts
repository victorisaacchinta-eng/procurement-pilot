// Thin client for the FastAPI backend. Every function here maps to one
// endpoint in backend/main.py. Full contract is browsable at
// http://localhost:8000/docs while the backend is running.
//
// Types below are checked directly against the SQL schema in memory.py,
// not guessed from the response shape, so fields like fail_next_order,
// quantity_fulfilled, and total_spent are all present even though a
// quick look at a sample response might not surface them.

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

export type TraceStep = {
  id: number;
  run_id: number;
  step_number: number;
  step_type: "plan" | "tool_call" | "tool_result" | "decision";
  content: Record<string, unknown> & { event?: string };
  created_at: number;
};

export type AgentRunResult = {
  run_id: number;
  objective: string;
  summary: string;
  trace: TraceStep[];
};

export type Vendor = {
  id: number;
  name: string;
  category: string;
  reliability_score: number;
  is_available: number;
  fail_next_order: number;
  notes: string | null;
};

// order.status can be: placed | partial | failed | rejected |
// needs_approval | over_budget | exceeds_shortage
export type Order = {
  id: number;
  vendor_id: number;
  vendor_name: string;
  item: string;
  quantity: number;
  quantity_fulfilled: number;
  unit: string;
  price: number;
  total_spent: number;
  status: string;
  run_id: number;
  placed_at: number;
};

// GET /inventory returns a dict keyed by item name, not an array.
export type InventoryMap = Record<string, { quantity: number; unit: string }>;

export type AgentRun = {
  id: number;
  objective: string;
  budget: number | null;
  status: string;
  started_at: number;
  finished_at: number | null;
};

export type TraceResponse = {
  run: AgentRun;
  trace: TraceStep[];
};

export type KitchenRunResult = AgentRunResult & {
  shortage?: Record<string, { quantity: number; unit: string }>;
  requirements?: Record<string, { quantity: number; unit: string }>;
  status?: "no_action_needed";
  message?: string;
  budget?: number;
  spent?: number;
};

// Error thrown for a non-2xx response. message carries FastAPI's
// {"detail": ...} when the body has one, so the UI can say what went
// wrong (for example which dish was unknown) instead of only the status.
export class ApiError extends Error {
  constructor(message: string, public status: number) {
    super(message);
    this.name = "ApiError";
  }
}

async function apiError(res: Response, prefix: string): Promise<ApiError> {
  let detail: unknown;
  try {
    detail = (await res.json())?.detail;
  } catch {
    // Body was empty or not JSON; fall back to the status code.
  }
  // HTTPException gives a string; request validation (422) gives a list.
  let reason = "";
  if (typeof detail === "string") {
    reason = detail;
  } else if (Array.isArray(detail)) {
    reason = detail
      .map((d) => (d && typeof d.msg === "string" ? d.msg : ""))
      .filter(Boolean)
      .join("; ");
  }
  return new ApiError(`${prefix}: ${reason || res.status}`, res.status);
}

export async function runAgent(objective: string): Promise<AgentRunResult> {
  const res = await fetch(`${API_URL}/agent/run`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ objective }),
  });
  if (!res.ok) throw await apiError(res, "Agent run failed");
  return res.json();
}

export async function runKitchenProcurement(
  menu: string[],
  studentCount: number,
  budget?: number
): Promise<KitchenRunResult> {
  const res = await fetch(`${API_URL}/kitchen/run-procurement`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ menu, student_count: studentCount, budget }),
  });
  if (!res.ok) throw await apiError(res, "Kitchen run failed");
  return res.json();
}

export async function getTrace(runId: number): Promise<TraceResponse> {
  const res = await fetch(`${API_URL}/agent/trace/${runId}`);
  if (!res.ok) throw new Error(`Failed to load trace for run ${runId}`);
  return res.json();
}

export async function getVendors(): Promise<Vendor[]> {
  const res = await fetch(`${API_URL}/vendors`);
  if (!res.ok) throw new Error("Failed to load vendors");
  return res.json();
}

export async function getOrders(): Promise<Order[]> {
  const res = await fetch(`${API_URL}/orders`);
  if (!res.ok) throw new Error("Failed to load orders");
  return res.json();
}

export async function getInventory(): Promise<InventoryMap> {
  const res = await fetch(`${API_URL}/inventory`);
  if (!res.ok) throw new Error("Failed to load inventory");
  return res.json();
}

export async function setInventory(item: string, quantity: number, unit: string) {
  const res = await fetch(`${API_URL}/inventory/set`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ item, quantity, unit }),
  });
  if (!res.ok) throw await apiError(res, "Failed to update inventory");
  return res.json();
}

export async function setVendorAvailability(vendorName: string, available: boolean) {
  const res = await fetch(`${API_URL}/demo/set-vendor-availability`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ vendor_name: vendorName, available }),
  });
  if (!res.ok) throw new Error("Failed to set vendor availability");
  return res.json();
}

export async function setFailNextOrder(vendorName: string, shouldFail: boolean) {
  const res = await fetch(`${API_URL}/demo/fail-next-order`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ vendor_name: vendorName, should_fail: shouldFail }),
  });
  if (!res.ok) throw new Error("Failed to set fail-next-order");
  return res.json();
}
