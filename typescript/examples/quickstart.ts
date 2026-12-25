/** The gateway without a model: run `node examples/quickstart.ts`. */
import { AGENT, gateway, MANAGER, USER } from "./support-tools.ts";

const session = gateway.session({ principal: USER, agent: AGENT });
const show = async (name: string, args: object) => {
  const result = await session.call(name, args);
  console.log("  ", result.toModelText());
  return result;
};

console.log("1. A read runs straight away");
await show("get_order", { orderId: "A-100" });

console.log("2. Bad arguments come back with a fix");
await show("get_order", { order: "A-100" });

console.log("3. A repeated write runs once");
await show("create_ticket", { subject: "Late" });
await show("create_ticket", { subject: "Late" });

console.log("4. A refund waits for a person, who sees exactly what will run");
const refund = await show("refund_order", { orderId: "A-100", amountPence: 2_500 });
const [request] = await gateway.pendingApprovals("acme");
console.log("   Approver sees:", request?.preview);

console.log("5. Once approved, that exact call runs");
await gateway.approve(refund.approvalId!, MANAGER);
console.log("  ", (await session.resume(refund.approvalId!)).toModelText());
