"use strict";

// Input totals are confirmed, post-promotion line totals, not catalogue prices.
// This reference calculator has no transport and cannot debit a wallet.
function allocateInvoice(lines, gross, debit) {
    const whole = n => Number.isSafeInteger(n) && n >= 0;
    if (!Array.isArray(lines) || !lines.length || !whole(gross) || !whole(debit)) throw Error("Invalid quote");
    let sum = 0n, eligible = 0n;
    for (const row of lines) {
        if (!row || !whole(row.net) || !whole(row.quantity) || !row.quantity || typeof row.eligible !== "boolean") {
            throw Error("Invalid invoice line");
        }
        sum += BigInt(row.net);
        if (row.eligible) eligible += BigInt(row.net);
    }
    if (sum !== BigInt(gross) || BigInt(debit) > eligible) throw Error("Inconsistent or ineligible debit");
    let assigned = 0n;
    const parts = lines.map((row, index) => {
        const numerator = row.eligible ? BigInt(row.net) * BigInt(debit) : 0n;
        const share = eligible ? numerator / eligible : 0n;
        assigned += share;
        return {index, share, remainder: eligible ? numerator % eligible : 0n};
    });
    const byRemainder = parts.filter(p => p.remainder).sort((a, b) =>
        a.remainder === b.remainder ? a.index - b.index : a.remainder > b.remainder ? -1 : 1);
    for (let i = 0; i < Number(BigInt(debit) - assigned); i++) byRemainder[i].share++;
    return parts.map(({index, share}) => {
        const qty = BigInt(lines[index].quantity), net = BigInt(lines[index].net) - share;
        const low = net / qty, extra = net % qty;
        // Some totals cannot be represented by one kopeck-denominated unit price.
        const units = [{quantity:Number(qty - extra), price:Number(low)}];
        if (extra) units.push({quantity:Number(extra), price:Number(low + 1n)});
        return {index, debit:Number(share), cash:Number(net), units};
    });
}

module.exports = {allocateInvoice};
if (require.main === module) {
    const {lines, gross, debit} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
    process.stdout.write(JSON.stringify(allocateInvoice(lines, gross, debit)) + "\n");
}
