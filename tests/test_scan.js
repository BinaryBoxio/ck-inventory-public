// Tests for the scan reader in service/pwa/index.html (the part between the scan-core
// markers): no browser, no network. Run from the repo root:
//     node tests/test_scan.js
// Exit 0 only if every check passed.
const fs = require("fs");
const path = require("path");
const html = fs.readFileSync(process.argv[2] || path.join(__dirname, "..", "service", "pwa", "index.html"), "utf8");
const core = html.split("// <scan-core>")[1].split("// </scan-core>")[0];
const api = new Function("//" + core + "; return {scanCollector, scanOBJ, scanPLY, scanGLB, scanRead, scanBounds, scanGrid, SCAN_MAX};")();
let pass = 0, fail = 0;
const check = (name, ok, detail) => { ok ? pass++ : fail++; console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  " + JSON.stringify(detail))); };
const near = (a, b, tol) => Math.abs(a - b) <= tol;
// A room 5 m (x) by 4 m (z), 2.4 m high (y up): points on the four walls and the floor.
const room = [];
let seed = 7; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
for(let i = 0; i < 40000; i++){
  const w = i % 5, a = rnd(), h = rnd() * 2.4;
  if(w === 0) room.push([a * 5, h, 0]); else if(w === 1) room.push([a * 5, h, 4]);
  else if(w === 2) room.push([0, h, a * 4]); else if(w === 3) room.push([5, h, a * 4]);
  else room.push([a * 5, 0, rnd() * 4]);
}
// plus a cabinet-shaped block in one corner, so mirror and turn can be told apart
for(let i = 0; i < 4000; i++) room.push([0.2 + rnd() * 0.6, rnd() * 1.8, 0.2 + rnd() * 0.3]);
const N = room.length;
const obj = "# test\no room\n" + room.map(p => `v ${p[0].toFixed(4)} ${p[1].toFixed(4)} ${p[2].toFixed(4)}`).join("\n") + "\nvn 0 1 0\nf 1 2 3\n";
const enc = s => { const u = new Uint8Array(s.length); for(let i = 0; i < s.length; i++) u[i] = s.charCodeAt(i); return u; };

// OBJ
let pts = api.scanRead("room.obj", enc(obj).buffer);
check("OBJ: every vertex read, nothing else", pts.length === 3 * N, pts.length / 3);
let b = api.scanBounds(pts);
check("OBJ: bounds are the room", near(b.hi[0] - b.lo[0], 5, .1) && near(b.hi[1] - b.lo[1], 2.4, .1) && near(b.hi[2] - b.lo[2], 4, .1), b);
// PLY ascii, with colour columns before xyz would break a naive reader: put them after and before
const plyA = "ply\nformat ascii 1.0\nelement vertex " + N + "\nproperty uchar red\nproperty float x\nproperty float y\nproperty float z\nelement face 0\nproperty list uchar int vertex_indices\nend_header\n" +
  room.map(p => `200 ${p[0]} ${p[1]} ${p[2]}`).join("\n") + "\n";
pts = api.scanRead("room.ply", enc(plyA).buffer);
b = api.scanBounds(pts);
check("PLY ascii: read with a colour column first", pts.length === 3 * N && near(b.hi[0] - b.lo[0], 5, .1) && near(b.hi[2] - b.lo[2], 4, .1), [pts.length / 3, b]);
// PLY binary little endian: double x, float y, uchar r, float z (mixed sizes)
const headB = "ply\nformat binary_little_endian 1.0\nelement vertex " + N + "\nproperty double x\nproperty float y\nproperty uchar red\nproperty float z\nend_header\n";
const stride = 8 + 4 + 1 + 4, bufB = new ArrayBuffer(headB.length + N * stride), dvB = new DataView(bufB);
new Uint8Array(bufB).set(enc(headB));
room.forEach((p, i) => { const o = headB.length + i * stride; dvB.setFloat64(o, p[0], true); dvB.setFloat32(o + 8, p[1], true); dvB.setUint8(o + 12, 9); dvB.setFloat32(o + 13, p[2], true); });
pts = api.scanRead("room.ply", bufB);
b = api.scanBounds(pts);
check("PLY binary: mixed column sizes read right", pts.length === 3 * N && near(b.hi[0] - b.lo[0], 5, .1) && near(b.hi[1] - b.lo[1], 2.4, .1) && near(b.hi[2] - b.lo[2], 4, .1), b);
let threw = ""; try{ api.scanRead("x.ply", bufB.slice(0, headB.length + 100)); }catch(e){ threw = e.message; }
check("PLY cut short is refused, not half-read", /cut short/.test(threw), threw);
// GLB: the mesh is stored Z-up and a node rotates it -90° about X to make it Y-up, scaled x2
const pos = new Float32Array(3 * N); room.forEach((p, i) => { pos[3*i] = p[0] / 2; pos[3*i+1] = -p[2] / 2; pos[3*i+2] = p[1] / 2; });
const s = Math.SQRT1_2;
const gj = JSON.stringify({asset: {version: "2.0"}, scene: 0, scenes: [{nodes: [0]}],
  nodes: [{children: [1], scale: [2, 2, 2]}, {mesh: 0, rotation: [-s, 0, 0, s]}],
  meshes: [{primitives: [{attributes: {POSITION: 0}}]}],
  accessors: [{bufferView: 0, componentType: 5126, count: N, type: "VEC3"}],
  bufferViews: [{buffer: 0, byteOffset: 0, byteLength: pos.byteLength}], buffers: [{byteLength: pos.byteLength}]});
const jpad = gj + " ".repeat((4 - gj.length % 4) % 4);
const glb = new ArrayBuffer(12 + 8 + jpad.length + 8 + pos.byteLength), gd = new DataView(glb);
gd.setUint32(0, 0x46546C67, true); gd.setUint32(4, 2, true); gd.setUint32(8, glb.byteLength, true);
gd.setUint32(12, jpad.length, true); gd.setUint32(16, 0x4E4F534A, true); new Uint8Array(glb, 20, jpad.length).set(enc(jpad));
gd.setUint32(20 + jpad.length, pos.byteLength, true); gd.setUint32(24 + jpad.length, 0x004E4942, true);
new Uint8Array(glb, 28 + jpad.length).set(new Uint8Array(pos.buffer));
pts = api.scanRead("room.glb", glb);
b = api.scanBounds(pts);
check("GLB: node rotation and scale applied (back to 5 x 2.4 x 4, y up)", pts.length === 3 * N && near(b.hi[0] - b.lo[0], 5, .1) && near(b.hi[1] - b.lo[1], 2.4, .1) && near(b.hi[2] - b.lo[2], 4, .1), b);
// refusals
for(const [nm, buf, rx] of [["scan.usdz", enc("PK\u0003\u0004zzzz").buffer, /USDZ/], ["scan.zip", enc("PK\u0003\u0004zzzz").buffer, /zipped/], ["notes.txt", enc("hello there, no scan in here").buffer, /no scan found/]]){
  threw = ""; try{ api.scanRead(nm, buf); }catch(e){ threw = e.message; }
  check("refused with a reason: " + nm, rx.test(threw), threw);
}
// flattening
pts = api.scanRead("room.obj", enc(obj).buffer); b = api.scanBounds(pts);
const spans = [0, 1, 2].map(a => b.hi[a] - b.lo[a]);
check("first guess flattens the height (y) for this room", [0, 1, 2].sort((p, q) => spans[p] - spans[q])[0] === 1);
let g = api.scanGrid(pts, b, 1, 0, false, 500);
check("from above: 5 m wide, 5:4 picture", g.W === 500 && near(g.aspect, 1.25, .03) && near(g.span, 5, .1), [g.W, g.H, g.span]);
const ink = (g, x0, x1, y0, y1) => { let n = 0; for(let y = Math.floor(y0 * g.H); y < y1 * g.H; y++) for(let x = Math.floor(x0 * g.W); x < x1 * g.W; x++) if(g.grid[y * g.W + x]) n++; return n; };
check("walls are drawn, the middle of the floor is lighter than a wall", ink(g, 0, 1, 0, .02) > ink(g, .3, .7, .49, .51) * .5 && g.mx > 3, g.mx);
const corner = g => ["tl", "tr", "bl", "br"].map(k => [k, ink(g, k[1] === "l" ? .03 : .8, k[1] === "l" ? .2 : .97, k[0] === "t" ? .03 : .15, k[0] === "t" ? .15 : .97) ]);
const dens = g => { const q = (x0, x1, y0, y1) => { let n = 0; for(let y = Math.floor(y0 * g.H); y < y1 * g.H; y++) for(let x = Math.floor(x0 * g.W); x < x1 * g.W; x++) n += g.grid[y * g.W + x]; return n; };
  const c = {tl: q(.03, .2, .03, .2), tr: q(.8, .97, .03, .2), bl: q(.03, .2, .8, .97), br: q(.8, .97, .8, .97)}; return Object.keys(c).sort((a, z) => c[z] - c[a])[0]; };
const c0 = dens(g), c1 = dens(api.scanGrid(pts, b, 1, 1, false, 500)), c2 = dens(api.scanGrid(pts, b, 1, 2, false, 500)), cm = dens(api.scanGrid(pts, b, 1, 0, true, 500));
const cw = {tl: "tr", tr: "br", br: "bl", bl: "tl"}, mir = {tl: "tr", tr: "tl", bl: "br", br: "bl"};
check("turn moves the cabinet corner a quarter clockwise", c1 === cw[c0] && c2 === cw[cw[c0]], [c0, c1, c2]);
check("mirror swaps left and right", cm === mir[c0], [c0, cm]);
g = api.scanGrid(pts, b, 1, 1, false, 500);
check("a quarter turn swaps the picture's shape (4:5) and width (4 m)", near(g.aspect, 0.8, .03) && near(g.span, 4, .1), [g.aspect, g.span]);
g = api.scanGrid(pts, b, 2, 0, false, 500);
check("from the front: 5 m wide, 2.4 m high", near(g.span, 5, .1) && near(g.span / g.aspect, 2.4, .1), [g.span, g.aspect]);
// hiding the floor and ceiling: the open floor empties, the walls and the cabinet stay
g = api.scanGrid(pts, b, 1, 0, false, 500, false); const gb = api.scanGrid(pts, b, 1, 0, false, 500, true);
check("hide floor/ceiling: open floor goes blank, walls and cabinet stay",
  ink(g, .4, .6, .4, .6) > 50 && ink(gb, .4, .6, .4, .6) === 0 && ink(gb, 0, 1, 0, .02) > 100 && gb.mx > 3 && near(gb.aspect, g.aspect, .001),
  [ink(g, .4, .6, .4, .6), ink(gb, .4, .6, .4, .6), ink(gb, 0, 1, 0, .02)]);
// one stray point far away must not shrink the room
const stray = api.scanRead("s.obj", enc(obj + "v 900 900 900\n").buffer); const bs = api.scanBounds(stray);
check("one stray point does not stretch the map", near(bs.hi[0] - bs.lo[0], 5, .1), bs);
// thinning a huge scan: 2.9M points -> at most 1.2M, same bounds
const c = api.scanCollector(); seed = 3;
for(let i = 0; i < 2900000; i++) c.add(rnd() * 5, rnd() * 2.4, rnd() * 4);
const big = c.done(), bb = api.scanBounds(big);
check("2.9M points thinned evenly to <= 1.2M, bounds kept", big.length / 3 <= 2 * api.SCAN_MAX && big.length / 3 >= api.SCAN_MAX / 2 && near(bb.hi[0] - bb.lo[0], 5, .15) && near(bb.hi[2] - bb.lo[2], 4, .15), [big.length / 3, bb]);
console.log(`\n${pass}/${pass + fail} passed`); process.exit(fail ? 1 : 0);
