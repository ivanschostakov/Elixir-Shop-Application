"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const {allocateInvoice} = require("./allocate-invoice-kopecks.cjs");
const goods = (net, quantity=1) => ({net, quantity, eligible:true});

test("welcome discount is already in the order; exactly 10 rubles off goods and no delivery discount", () => {
    const r = allocateInvoice([goods(42272), goods(170928), {net:35210,quantity:1,eligible:false}], 248410, 1000);
    assert.deepEqual(r.map(p => p.cash), [42074,170126,35210]);
    assert.equal(r.reduce((s,p) => s+p.cash,0), 247410);
});
test("tie breaking and multi-unit rounding conserve every unit and every kopeck", () => {
    for(let debit=0;debit<=105;debit++) {
        const rows=[goods(35,3),goods(35,3),goods(35,3)];
        const r=allocateInvoice(rows,105,debit);
        assert.equal(r.reduce((s,p)=>s+p.debit,0),debit);
        for(const p of r) {
            assert.equal(p.cash+p.debit,35);
            assert.equal(p.units.reduce((s,u)=>s+u.quantity,0),3);
            assert.equal(p.units.reduce((s,u)=>s+u.price*u.quantity,0),p.cash);
        }
    }
    assert.deepEqual(allocateInvoice([goods(1),goods(1)],2,1).map(p=>p.debit),[1,0]);
});
test("never repairs an inconsistent quote or spends against an ineligible line", () => {
    for(const [rows,g,d] of [
        [[goods(100)],99,1], [[goods(100)],100,-1], [[goods(100)],100,1.25],
        [[{net:100,quantity:1,eligible:false}],100,1], [[goods(0,0)],0,0],
    ]) assert.throws(()=>allocateInvoice(rows,g,d));
    assert.deepEqual(allocateInvoice([goods(0)],0,0)[0].units,[{quantity:1,price:0}]);
});
