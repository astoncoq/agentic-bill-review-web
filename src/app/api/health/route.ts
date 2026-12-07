import { NextResponse } from "next/server";
import { configured } from "@/lib/app-config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET() {
  return NextResponse.json(
    {
      status: "ok",
      app: "agentic-bill-review-web",
      phase: 0,
      runtime: "nodejs",
      nodeVersion: process.version,
      timestamp: new Date().toISOString(),
      integrations: {
        customerBillApi: configured(process.env.CUSTOMER_BILL_API_URL),
        billReviewApi: configured(process.env.BILL_REVIEW_API_URL),
        catalogApi: configured(process.env.CATALOG_API_URL),
        supabase: configured(process.env.SUPABASE_URL),
        anthropic: configured(process.env.ANTHROPIC_API_KEY),
      },
    },
    {
      headers: {
        "Cache-Control": "no-store",
      },
    },
  );
}
