  ensureGLTF(){
    if (window.THREE && THREE.GLTFLoader) return Promise.resolve();
    if (this._gltfPromise) return this._gltfPromise;
    const urls = [
      'https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/loaders/GLTFLoader.js',
      'https://unpkg.com/three@0.128.0/examples/js/loaders/GLTFLoader.js',
      'https://threejs.org/examples/js/loaders/GLTFLoader.js'
    ];
    this._gltfPromise = new Promise((resolve, reject) => {
      let i = 0;
      const tryNext = () => {
        if (window.THREE && THREE.GLTFLoader){ resolve(); return; }
        if (i >= urls.length){ this._gltfPromise = null; reject(new Error('GLTFLoader unavailable')); return; }
        const s = document.createElement('script');
        s.src = urls[i++]; s.async = false;
        s.onload = () => setTimeout(() => { (window.THREE && THREE.GLTFLoader) ? resolve() : tryNext(); }, 120);
        s.onerror = tryNext;
        document.head.appendChild(s);
      };
      tryNext();
    });
    return this._gltfPromise;
  }

  /* ---------- three.js scene ---------- */
  initThree(){
    const accent = new THREE.Color(this.props.accentColor || '#7aa2ff');
    const canvas = this.canvasRef.current;
    const cont = this.containerRef.current;
    const w = cont.clientWidth, h = cont.clientHeight;

    const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.setSize(w, h, false);
    renderer.setClearColor(0x000000, 0);
    renderer.outputEncoding = THREE.sRGBEncoding;
    this.renderer = renderer;

    const scene = new THREE.Scene();
    this.scene = scene;
    const camera = new THREE.PerspectiveCamera(38, w/h, 0.1, 100);
    camera.position.set(0, -0.42, 5.5);   // larger face fills the frame; mouth above the mic
    camera.lookAt(0, -0.42, 0);
    this.camera = camera;

    scene.add(new THREE.HemisphereLight(0x9fb4dd, 0x141821, 0.9));
    const key = new THREE.DirectionalLight(0xffffff, 1.15);
    key.position.set(2.5, 3.5, 4);
    scene.add(key);
    const fill = new THREE.DirectionalLight(0xbcd0ff, 0.4);
    fill.position.set(-3, 1, 2);
    scene.add(fill);
    const accentLight = new THREE.PointLight(accent.getHex(), 1.1, 14);
    accentLight.position.set(-3, 0.6, 2.2);
    scene.add(accentLight);
    this.accentLight = accentLight;

    // placeholder character
    const headGroup = new THREE.Group();
    scene.add(headGroup);
    headGroup.visible = false; // shown only if there's no saved model (prevents the ball flashing)
    this.headGroup = headGroup;
    const skin = new THREE.MeshStandardMaterial({ color: 0xeef1f7, roughness: 0.4, metalness: 0.08 });
    const head = new THREE.Mesh(new THREE.SphereGeometry(1, 64, 64), skin);
    head.scale.set(1, 1.07, 0.95);
    headGroup.add(head);
    const eyeMat = new THREE.MeshStandardMaterial({ color: 0x222a3b, roughness: 0.15, metalness: 0.35 });
    const hiMat = new THREE.MeshBasicMaterial({ color: 0xffffff });
    const browMat = new THREE.MeshStandardMaterial({ color: 0x2a3346, roughness: 0.6 });
    this.eyes = []; this.brows = [];
    [-1, 1].forEach(s => {
      const g = new THREE.Group();
      g.add(new THREE.Mesh(new THREE.SphereGeometry(0.14, 32, 32), eyeMat));
      const hi = new THREE.Mesh(new THREE.SphereGeometry(0.045, 16, 16), hiMat);
      hi.position.set(0.05, 0.05, 0.11); g.add(hi);
      g.position.set(0.33 * s, 0.13, 0.85); g.userData.baseY = 0.13;
      headGroup.add(g); this.eyes.push(g);
      const brow = new THREE.Mesh(new THREE.BoxGeometry(0.32, 0.055, 0.1), browMat);
      brow.position.set(0.33 * s, 0.42, 0.9); brow.userData.baseY = 0.42;
      headGroup.add(brow); this.brows.push(brow);
    });
    const mouthMat = new THREE.MeshStandardMaterial({ color: 0x14192a, roughness: 0.55 });
    const mouth = new THREE.Mesh(new THREE.SphereGeometry(1, 32, 32), mouthMat);
    mouth.position.set(0, -0.36, 0.84);
    mouth.scale.set(0.34, this.mouthOpen, 0.16);
    headGroup.add(mouth);
    this.mouth = mouth;

    // model holder
    this.modelGroup = new THREE.Group();
    scene.add(this.modelGroup);

    // second holder for a dedicated "sleeping" mesh (swapped in for that status)
    this.sleepGroup = new THREE.Group();
    this.sleepGroup.visible = false;
    scene.add(this.sleepGroup);

    // reactive ring
    const ringMat = new THREE.MeshStandardMaterial({ color: accent, emissive: accent, emissiveIntensity: 0.5, roughness: 0.4, metalness: 0.3 });
    const ring = new THREE.Mesh(new THREE.TorusGeometry(1.62, 0.022, 16, 140), ringMat);
    ring.position.set(0, 0, -0.25);
    ring.visible = !!this.props.showHalo; // halo removed by default; toggle in Tweaks
    scene.add(ring);
    this.ring = ring;

    this.clock = new THREE.Clock();
    const resize = () => {
      const W = cont.clientWidth, H = cont.clientHeight;
      renderer.setSize(W, H, false);
      camera.aspect = W / H; camera.updateProjectionMatrix();
    };
    this.ro = new ResizeObserver(resize);
    this.ro.observe(cont);
  }

  getModelInfo(){
    const out = { loaded: this.modelLoaded, meshes: 0, totalVerts: 0, materials: [], box: null, scale: this.modelBaseScale };
    if (!this.modelGroup) return out;
    const box = new THREE.Box3().setFromObject(this.modelGroup);
    out.box = { min: box.min.toArray().map(n => +n.toFixed(2)), max: box.max.toArray().map(n => +n.toFixed(2)) };
    this.modelGroup.traverse(o => {
      if (o.isMesh){
        out.meshes++;
        if (o.geometry && o.geometry.attributes.position) out.totalVerts += o.geometry.attributes.position.count;
        const m = o.material; const mm = Array.isArray(m) ? m[0] : m;
        out.materials.push({ type: mm && mm.type, transparent: mm && mm.transparent, opacity: mm && mm.opacity, map: !!(mm && mm.map), skinned: !!o.isSkinnedMesh });
      }
    });
    return out;
  }

  /* ---------- model loading ---------- */
  onPickFile(){ if (this.fileRef.current) this.fileRef.current.click(); }

  setTongueColor(hex){
    this.setState({ tongueColor: hex }, () => {
      if (this.mouthAnchor && this.jawMode === 'close' && !this.blendActive) this.buildTongue(this.mouthAnchor);
    });
  }

  // ---- second "sleeping" mesh ----
  handleSleepFile(file){
    if (!file) return;
    const name = file.name || 'sleeping';
    const ext = name.split('.').pop().toLowerCase();
    if (ext !== 'glb' && ext !== 'gltf'){ this.setState({ sleepName: 'Use a .glb / .gltf file' }); return; }
    this.setState({ sleepName: 'loading ' + name + '\u2026' });
    file.arrayBuffer().then(buf => { this.loadSleepBuffer(buf, name); this.saveBlob('sleeping', buf, name); })
      .catch(() => this.setState({ sleepName: 'Could not read that file' }));
  }
  loadSleepBuffer(buf, name){
    this.ensureGLTF().then(() => {
      const ext = (name || '').split('.').pop().toLowerCase();
      const loader = new THREE.GLTFLoader();
      const onLoad = (gltf) => this.placeSleepModel(gltf, name);
      const onErr = (e) => { console.warn('sleep glb error', e); this.setState({ sleepName: 'Failed to parse' }); };
      try { if (ext === 'gltf') loader.parse(new TextDecoder().decode(buf), '', onLoad, onErr); else loader.parse(buf, '', onLoad, onErr); }
      catch (e) { onErr(e); }
    }).catch(() => this.setState({ sleepName: '3D loader blocked' }));
  }
  placeSleepModel(gltf, name){
    const root = gltf.scene || gltf.scenes[0];
    if (!root) { this.setState({ sleepName: 'No scene in model' }); return; }
    while (this.sleepGroup.children.length) this.sleepGroup.remove(this.sleepGroup.children[0]);
    const box = new THREE.Box3().setFromObject(root);
    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z) || 1;
    const s = 2.7 / maxDim;
    root.position.sub(center);
    root.traverse(o => {
      if (o.isMesh && o.material){
        const ms = Array.isArray(o.material) ? o.material : [o.material];
        ms.forEach(m => { m.side = THREE.DoubleSide; if (m.map) m.map.encoding = THREE.sRGBEncoding; m.needsUpdate = true; });
        o.frustumCulled = false;
      }
    });
    this.sleepGroup.add(root);
    this.sleepGroup.scale.setScalar(s);
    this.sleepGroup.position.set(0, 0, 0);
    this.sleepLoaded = true;
    this.setState({ sleepName: name });
  }

  handleFile(file){
    if (!file) return;
    const name = file.name || 'model';
    const ext = name.split('.').pop().toLowerCase();
    if (ext !== 'glb' && ext !== 'gltf'){
      this.setState({ loadError: 'Please use a .glb or .gltf file', modelName: '' });
      return;
    }
    this.setState({ loadError: '', modelName: 'loading ' + name + '\u2026' });
    file.arrayBuffer().then(buf => {
      this.loadModelBuffer(buf, name);
      this.saveModel(buf, name);
    }).catch(() => this.setState({ loadError: 'Could not read that file', modelName: '' }));
  }

  loadModelBuffer(buf, name){
    this.ensureGLTF().then(() => {
      const ext = name.split('.').pop().toLowerCase();
      const loader = new THREE.GLTFLoader();
      const onLoad = (gltf) => this.placeModel(gltf, name);
      const onErr = (e) => { console.warn('glb load error', e); this.setState({ loadError: 'Failed to parse the model', modelName: '', loadingModel: false }); };
      try {
        if (ext === 'gltf') loader.parse(new TextDecoder().decode(buf), '', onLoad, onErr);
        else loader.parse(buf, '', onLoad, onErr);
      } catch (e) { onErr(e); }
    }).catch(() => this.setState({ loadError: '3D loader blocked \u2014 check network / reload', modelName: '', loadingModel: false }));
  }

  placeModel(gltf, name){
    const root = gltf.scene || gltf.scenes[0];
    if (!root) { this.setState({ loadError: 'No scene in model', modelName: '' }); return; }

    // clear previous
    while (this.modelGroup.children.length) this.modelGroup.remove(this.modelGroup.children[0]);
    this.mouthMorphs = []; this.blinkMorphs = [];

    // fit & center
    const box = new THREE.Box3().setFromObject(root);
    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z) || 1;
    const s = 2.7 / maxDim;
    root.position.sub(center);
    // robustness: many exported meshes have inverted winding / linear textures
    root.traverse(o => {
      if (o.isMesh && o.material){
        const ms = Array.isArray(o.material) ? o.material : [o.material];
        ms.forEach(m => {
          m.side = THREE.DoubleSide;
          if (m.map) m.map.encoding = THREE.sRGBEncoding;
          m.needsUpdate = true;
        });
        o.frustumCulled = false;
      }
    });
    this.modelGroup.add(root);
    this.modelGroup.scale.setScalar(s);
    this.modelGroup.position.set(0, 0, 0);
    this.modelBaseScale = s;

    // pick the highest-poly mesh as the primary (for vertex-blend lip-sync)
    let best = null, bestN = -1;
    root.traverse(o => {
      if (o.isMesh && o.geometry && o.geometry.attributes.position){
        const n = o.geometry.attributes.position.count;
        if (n > bestN){ bestN = n; best = o; }
      }
    });
    this.primaryMesh = best;
    // a new open model invalidates any prior blend
    this.blendActive = false;
    this.openPositions = best ? new Float32Array(best.geometry.attributes.position.array) : null;

    // collect morph targets
    const mouthRe = /(mouth.*open|jaw.?open|mouthopen|jawopen|viseme|lipsync|mbp|\baa\b|\bah\b|\boh\b)/i;
    const blinkRe = /(blink|eyeclos|eye_close|eyesclosed|eye.?blink)/i;
    root.traverse(o => {
      if (o.isMesh && o.morphTargetDictionary && o.morphTargetInfluences){
        for (const keyRaw in o.morphTargetDictionary){
          const idx = o.morphTargetDictionary[keyRaw];
          const key = keyRaw.toLowerCase();
          if (mouthRe.test(key)) this.mouthMorphs.push({ mesh: o, idx, w: /open|aa|jaw/.test(key) ? 1 : 0.6 });
          else if (blinkRe.test(key)) this.blinkMorphs.push({ mesh: o, idx });
        }
      }
    });
    // fallback: any morph mentioning mouth / open / jaw
    if (!this.mouthMorphs.length){
      root.traverse(o => {
        if (o.isMesh && o.morphTargetDictionary){
          for (const keyRaw in o.morphTargetDictionary){
            const key = keyRaw.toLowerCase();
            if (key.includes('mouth') || key.includes('jaw') || key.includes('open'))
              this.mouthMorphs.push({ mesh: o, idx: o.morphTargetDictionary[keyRaw], w: 1 });
          }
        }
      });
    }

    // baked animations (idle, etc.)
    if (this.mixer) this.mixer.stopAllAction();
    this.mixer = null;
    if (gltf.animations && gltf.animations.length){
      this.mixer = new THREE.AnimationMixer(root);
      gltf.animations.forEach(clip => this.mixer.clipAction(clip).play());
    }

    this.modelLoaded = true;
    this.headGroup.visible = false;
    this.setState({ loadingModel: false });

    let note = name;
    this.proceduralJaw = false;
    if (this.mouthMorphs.length){
      note += '  \u00b7  ' + this.mouthMorphs.length + ' mouth shape' + (this.mouthMorphs.length > 1 ? 's' : '') + ' \u2192 lip-sync on';
      this.setState({ blendStatus: '', blendError: '' });
    } else if (!this.blendActive){
      this.computeJaw();
    }
    this.setState({ modelName: note, loadError: '' });
  }

  // Detect whether the model's mouth is CLOSED (→ open it on speech, clean) or OPEN
  // (→ close it at rest and open toward the sculpted pose on speech, best-effort), then
  // build the right lower-jaw vertex group + hinge. mouthMode prop can force either way.
  computeJaw(){
    const mesh = this.primaryMesh;
    if (!mesh || !this.openPositions){ this.proceduralJaw = false; return; }
    if (this.tongue && this.tongue.parent){ this.tongue.parent.remove(this.tongue); this.tongue = null; } // rebuilt only in close mode
    const arr = this.openPositions, count = arr.length / 3;
    let xMin = Infinity, xMax = -Infinity, yMin = Infinity, yMax = -Infinity, zMin = Infinity, zMax = -Infinity;
    for (let i = 0; i < count; i++){
      const x = arr[3*i], y = arr[3*i+1], z = arr[3*i+2];
      if (x < xMin) xMin = x; if (x > xMax) xMax = x;
      if (y < yMin) yMin = y; if (y > yMax) yMax = y;
      if (z < zMin) zMin = z; if (z > zMax) zMax = z;
    }
    const H = (yMax - yMin) || 1, D = (zMax - zMin) || 1, W = (xMax - xMin) || 1, cx = (xMin + xMax) / 2;
    const P = this.jawParams;
    const smooth = (e0, e1, x) => { let t = (x - e0) / (e1 - e0); t = t < 0 ? 0 : t > 1 ? 1 : t; return t * t * (3 - 2 * t); };
    // nose tip = most forward point along the vertical centerline
    const B = 48, prof = new Float32Array(B).fill(-Infinity);
    for (let i = 0; i < count; i++){
      const x = arr[3*i], y = arr[3*i+1], z = arr[3*i+2];
      if (Math.abs(x - cx) / (0.5 * W) < 0.16){ const bi = Math.max(0, Math.min(B-1, Math.floor((y - yMin) / H * B))); if (z > prof[bi]) prof[bi] = z; }
    }
    let noseZ = -Infinity, noseF = 0.45;
    for (let bi = Math.floor(B*0.2); bi < Math.floor(B*0.78); bi++){ if (prof[bi] > noseZ){ noseZ = prof[bi]; noseF = (bi + 0.5) / B; } }

    // mode: auto-detect by the share of recessed (interior/cavity) verts in the mouth band
    let mode = this.props.mouthMode || 'auto';
    if (mode === 'auto'){
      const yLo = yMin + H * (noseF - 0.17), yHi = yMin + H * (noseF - 0.02);
      let lipZ = -Infinity, inBand = 0;
      for (let i = 0; i < count; i++){ const x = arr[3*i], y = arr[3*i+1], z = arr[3*i+2];
        if (y >= yLo && y < yHi && Math.abs(x - cx) / (0.5 * W) < 0.18){ inBand++; if (z > lipZ) lipZ = z; } }
      const thr = lipZ - D * 0.13; let recessed = 0;
      for (let i = 0; i < count; i++){ const x = arr[3*i], y = arr[3*i+1], z = arr[3*i+2];
        if (y >= yLo && y < yHi && Math.abs(x - cx) / (0.5 * W) < 0.18 && z < thr) recessed++; }
      const ratio = inBand ? recessed / inBand : 0;
      this._mouthOpenRatio = +ratio.toFixed(3);
      mode = ratio > 0.22 ? 'open' : 'closed';
    } else {
      mode = (mode === 'close-at-rest') ? 'open' : 'closed';
    }

    const idx = [], wts = [];
    if (mode === 'closed'){
      // CLOSED-MOUTH SOURCE → jaw hinges DOWN to open on speech (rests closed). Upper lip fixed.
      const mouthLine = noseF - P.mouthBelowNose;
      const Hy = yMin + H * (noseF + P.hingeAboveNose), Hz = zMin + D * P.hingeZ;
      for (let i = 0; i < count; i++){
        const fy = (arr[3*i+1] - yMin) / H, fz = (arr[3*i+2] - zMin) / D;
        const wy = 1 - smooth(mouthLine - P.feather, mouthLine, fy);
        if (wy <= 0.001) continue;
        const wz = smooth(P.frontStart, P.frontEnd, fz);
        const w = wy * wz;
        if (w > 0.02){ idx.push(i); wts.push(w); }
      }
      if (idx.length < count * 0.002 || idx.length > count * 0.85){ this.proceduralJaw = false; return; }
      this.jawHinge = { y: Hy, z: Hz }; this.jawMode = 'open'; this.jawTravel = null;
      const mouthBi = Math.max(0, Math.min(B-1, Math.floor(mouthLine * B)));
      let mfz = prof[mouthBi]; if (!isFinite(mfz)) mfz = zMin + D * 0.8;
      this.buildCavity(cx, yMin + H * mouthLine, mfz, W, H, D);
      this.setState({ blendStatus: 'closed-mouth model \u00b7 jaw opens on speech (' + idx.length.toLocaleString() + ' verts)', blendError: '' });
    } else {
      // OPEN-MOUTH SOURCE → the UPPER LIP stays anchored; the lower jaw rotates UP to seal the
      // lips, and the tongue / lower interior travels rigidly with it (keeps its shape, no shear).
      const upperBotF = noseF - P.openMouthBelowNose;     // upper-lip bottom: at/above this is FIXED
      const lowerTopF = noseF - P.lowerLipBelowNose;      // lower-lip top (bottom of the opening)
      const midF = (upperBotF + lowerTopF) / 2;           // opening middle — interior split
      const Hy = yMin + H * (noseF + P.closeHingeAboveNose), Hz = zMin + D * P.closeHingeZ;
      // lip-plane depth (front) so we can flag interior (tongue/teeth/throat) verts
      let lipZ = -Infinity; const yl = yMin + H * (noseF - 0.15), yh = yMin + H * (noseF - 0.02);
      for (let i = 0; i < count; i++){ const x = arr[3*i], y = arr[3*i+1], z = arr[3*i+2];
        if (y >= yl && y < yh && Math.abs(x - cx) / (0.5 * W) < 0.2 && z > lipZ) lipZ = z; }
      const interiorThr = lipZ - D * 0.10;
      for (let i = 0; i < count; i++){
        const x = arr[3*i], y = arr[3*i+1], z = arr[3*i+2];
        const fx = Math.abs(x - cx) / (0.5 * W), fy = (y - yMin) / H, fz = (z - zMin) / D;
        // lower interior (tongue + lower teeth) rides with the jaw; upper interior (roof) stays
        const wInt = fy < midF ? 1 : (1 - smooth(midF, midF + 0.035, fy));
        // surface: upper lip fixed (above lowerTopF), lower lip + jaw lift. Confine tightly to the
        // central mouth/chin so the rigid sci-fi cheek panels never move.
        const feather = 0.03 + smooth(0.16, 0.50, fx) * 0.20;
        const wx = 1 - smooth(0.26, 0.46, fx);          // motion gone before the cheek panels
        const wzf = 0.4 + 0.6 * smooth(0.34, 0.66, fz);  // front (lips/chin) leads, sides trail
        const wSurf = (1 - smooth(lowerTopF - feather, lowerTopF, fy)) * wx * wzf;
        // CORNER-CRACK FIX (2026-11-10): interior vs surface used to be four HARD cut-offs
        // (z < interiorThr, fy > lowerTopF-0.06, fy < midF+0.02, fx < 0.22); neighbours either
        // side of a cut got weights ~1 vs ~0 and closing the jaw tore their triangle open (the
        // crack at the mouth corners). Each cut is now a smooth ramp centred on the same edge.
        const m = (1 - smooth(interiorThr - D * 0.08, interiorThr + D * 0.08, z))
                * (1 - smooth(0.14, 0.30, fx))
                * smooth(lowerTopF - 0.08, lowerTopF - 0.04, fy)
                * (1 - smooth(midF, midF + 0.04, fy));
        const w = wSurf + (wInt - wSurf) * m;
        if (w > 0.005){ idx.push(i); wts.push(w); }
      }
      if (idx.length < count * 0.002 || idx.length > count * 0.92){ this.proceduralJaw = false; return; }
      this.jawHinge = { y: Hy, z: Hz }; this.jawMode = 'close'; this.jawTravel = P.closeRest;
      if (this.cavity && this.cavity.parent) this.cavity.parent.remove(this.cavity);
      this.cavity = null; // interior glow is in front of any backing shell — a cavity wouldn't help
      this.mouthAnchor = { x: cx, y: yMin + H * midF, z: lipZ, w: W, h: H, d: D };
      this.buildTongue(this.mouthAnchor);
      this.setState({ blendStatus: 'open-mouth model \u00b7 closes at rest, opens on speech (' + idx.length.toLocaleString() + ' verts)', blendError: '' });
    }
    this.jawIdx = new Int32Array(idx);
    this.jawW = new Float32Array(wts);
    this.lastJawAngle = -999;
    this.proceduralJaw = true;
  }

  // Procedural tongue: a soft tapered form seated in the mouth cavity (child of the face mesh
  // so it travels with the head). Hidden behind the lips when sealed, revealed as they part.
  // The source GLB has no separable tongue, so we synthesize one — fully tweakable.
  buildTongue(a){
    if (this.tongue && this.tongue.parent) this.tongue.parent.remove(this.tongue);
    this.tongue = null;
    if (!this.primaryMesh || !a || this.props.showTongue === false) return;
    const geo = new THREE.SphereGeometry(1, 32, 22);
    const p = geo.attributes.position;
    for (let i = 0; i < p.count; i++){               // taper toward the tip (+z), flatten on top
      let x = p.getX(i), y = p.getY(i), z = p.getZ(i);
      const front = Math.max(0, z);                  // 0..1 toward the tip
      const taper = 1 - 0.45 * front;                // narrower at the tip
      x *= taper; y *= (1 - 0.25 * front) * (y > 0 ? 0.85 : 1); // slightly flatter top
      p.setXYZ(i, x, y, z);
    }
    geo.computeVertexNormals();
    const col = new THREE.Color(this.state.tongueColor || this.props.tongueColor || '#bf5566');
    const mat = new THREE.MeshStandardMaterial({ color: col, roughness: 0.5, metalness: 0.05,
      emissive: col.clone().multiplyScalar(0.22) });
    const t = new THREE.Mesh(geo, mat);
    t.scale.set(a.w * 0.058, a.h * 0.034, a.d * 0.072);  // compact; sits inside the mouth
    t.position.set(a.x, a.y - a.h * 0.05, a.z - a.d * 0.23); // recessed well behind the lips → never protrudes
    t.rotation.x = -0.24;                            // tip dips down toward the lower lip
    t.renderOrder = 0;
    this.primaryMesh.add(t);
    this.tongue = t;
    this.tongueBase = { y: t.position.y, z: t.position.z };
  }

  // Dark interior: a slightly shrunk, undeformed copy of the head sitting just inside the
  // outer shell. Any real opening — the mouth when the jaw drops, the nostrils — reveals it
  // as darkness. Robust because it's uniformly inside and never pokes through a curved surface.
  buildCavity(cx, mouthY, frontZ, W, H, D){
    if (this.cavity && this.cavity.parent) this.cavity.parent.remove(this.cavity);
    if (!this.primaryMesh) return;
    const geo = this.primaryMesh.geometry;
    geo.computeBoundingBox();
    const ctr = new THREE.Vector3(); geo.boundingBox.getCenter(ctr);
    const s = this.jawParams.innerScale;
    const cloneGeo = geo.clone();
    if (this.openPositions && cloneGeo.attributes.position.array.length === this.openPositions.length){
      cloneGeo.attributes.position.array.set(this.openPositions); // always the pristine closed pose
      cloneGeo.attributes.position.needsUpdate = true;
    }
    const inner = new THREE.Mesh(cloneGeo, new THREE.MeshBasicMaterial({ color: 0x05070c }));
    inner.scale.setScalar(s);
    inner.position.copy(ctr).multiplyScalar(1 - s); // scale about the head center
    inner.frustumCulled = false;
    inner.renderOrder = -1;
    this.primaryMesh.add(inner);
    this.cavity = inner;
  }

  recomputeJaw(){ // re-run after a jawParams tweak
    if (this.modelLoaded && !this.blendActive) this.computeJaw();
  }

  /* ---------- closed-mouth blend pose ---------- */
  onPickClosed(){ if (this.closedRef.current) this.closedRef.current.click(); }

  handleClosedFile(file){
    if (!file) return;
    if (!this.primaryMesh){ this.setState({ blendError: 'Load the open-mouth model first', blendStatus: '' }); return; }
    const name = file.name || 'closed';
    const ext = name.split('.').pop().toLowerCase();
    if (ext !== 'glb' && ext !== 'gltf'){ this.setState({ blendError: 'Use a .glb/.gltf', blendStatus: '' }); return; }
    this.setState({ blendError: '', blendStatus: 'reading closed pose\u2026' });
    file.arrayBuffer().then(buf => {
      this.setupBlendFromBuffer(buf, name);
      this.saveBlob('closed', buf, name);
    }).catch(() => this.setState({ blendError: 'Could not read file', blendStatus: '' }));
  }

  setupBlendFromBuffer(buf, name){
    const ext = name.split('.').pop().toLowerCase();
    const loader = new THREE.GLTFLoader();
    const onLoad = (gltf) => {
      const root = gltf.scene || (gltf.scenes && gltf.scenes[0]);
      let best = null, bestN = -1;
      root.traverse(o => {
        if (o.isMesh && o.geometry && o.geometry.attributes.position){
          const n = o.geometry.attributes.position.count;
          if (n > bestN){ bestN = n; best = o; }
        }
      });
      const openAttr = this.primaryMesh.geometry.attributes.position;
      if (!best){ this.setState({ blendError: 'No mesh in closed file', blendStatus: '' }); return; }
      if (best.geometry.attributes.position.count !== openAttr.count){
        this.setState({ blendError: 'Topology mismatch (' + best.geometry.attributes.position.count + ' vs ' + openAttr.count + ' verts) \u2014 needs the same mesh re-posed', blendStatus: '' });
        this.blendActive = false;
        return;
      }
      this.closedPositions = new Float32Array(best.geometry.attributes.position.array);
      // use the pristine open pose captured at model load (openAttr may already be mid-blend)
      if (!this.openPositions || this.openPositions.length !== openAttr.array.length)
        this.openPositions = new Float32Array(openAttr.array);
      this.blendAttr = openAttr;
      this.blendActive = true;
      this.proceduralJaw = false;
      this.lastBlendV = -1;
      this.setState({ blendError: '', blendStatus: 'lip-sync on \u00b7 ' + openAttr.count.toLocaleString() + ' verts blending' });
    };
    const onErr = () => this.setState({ blendError: 'Failed to parse closed model', blendStatus: '' });
    try {
      if (ext === 'gltf') loader.parse(new TextDecoder().decode(buf), '', onLoad, onErr);
      else loader.parse(buf, '', onLoad, onErr);
    } catch (e) { onErr(e); }
  }

  /* ---------- IndexedDB persistence ---------- */
  openDB(){
    return new Promise((res, rej) => {
      const r = indexedDB.open('aria-3d', 1);
      r.onupgradeneeded = () => r.result.createObjectStore('models');
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  }
  saveModel(buf, name){ this.saveBlob('current', buf, name); }
  saveBlob(key, buf, name){
    this.openDB().then(db => {
      const tx = db.transaction('models', 'readwrite');
      tx.objectStore('models').put({ buf, name }, key);
    }).catch(() => {});
  }
  getBlob(key){
    return this.openDB().then(db => new Promise(res => {
      const g = db.transaction('models', 'readonly').objectStore('models').get(key);
      g.onsuccess = () => res(g.result);
      g.onerror = () => res(null);
    }));
  }
  restoreSavedModel(){
    this.setState({ loadingModel: true });
    this.getBlob('current').then(rec => {
      if (rec && rec.buf){ this.setState({ modelName: 'loading your model\u2026' }); this.loadModelBuffer(rec.buf, rec.name || 'model.glb'); }
      else { this.headGroup.visible = true; this.setState({ loadingModel: false }); } // no saved model → show placeholder
    }).catch(() => { this.headGroup.visible = true; this.setState({ loadingModel: false }); });
    this.getBlob('sleeping').then(rec => { if (rec && rec.buf) this.loadSleepBuffer(rec.buf, rec.name || 'sleeping.glb'); }).catch(() => {});
  }

  /* ---------- drag & drop ---------- */
  onDragOver(e){ e.preventDefault(); if (!this.state.showDrop) this.setState({ showDrop: true }); }
  onDragLeave(e){ e.preventDefault(); const r = this.containerRef.current.getBoundingClientRect(); if (e.clientX <= r.left || e.clientX >= r.right || e.clientY <= r.top || e.clientY >= r.bottom) this.setState({ showDrop: false }); }
  onDrop(e){ e.preventDefault(); this.setState({ showDrop: false }); const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]; this.handleFile(f); }

  /* ---------- speech / animation ---------- */
  speechAmp(tt){
    const gate = Math.sin(tt * 3.0) > -0.35 ? 1 : 0.1;
    let a = (0.5 + 0.5 * Math.sin(tt * 20)) * (0.45 + 0.55 * Math.sin(tt * 7.7 + 1));
    return Math.max(0, a) * gate;
  }

  animate(){
    this.raf = requestAnimationFrame(() => this.animate());
    if (!this.renderer) return;
    const t = this.clock.getElapsedTime();
    const dt = Math.min(0.05, t - this.lastT); this.lastT = t;
    const phase = this.phase;

    if (t > this.nextBlink){ this.blinkStart = t; this.nextBlink = t + 2 + Math.random() * 3.2; }
    let blink = 1;
    const since = t - this.blinkStart;
    if (since < 0.16) blink = 1 - Math.sin((since / 0.16) * Math.PI) * 0.93;

    let amp = 0;
    if (phase === 'talking') amp = this.speechAmp(t - this.speakStart);

    // normalized mouth (0..1) for morph targets
    let mnTarget = 0;
    if (phase === 'talking') mnTarget = Math.min(1, amp * 1.12);
    this.mouthOpenNorm += (mnTarget - this.mouthOpenNorm) * 0.45;

    if (this.mixer) this.mixer.update(dt);

    if (this.modelLoaded){
      const v = this.mouthOpenNorm;
      this.mouthMorphs.forEach(m => { m.mesh.morphTargetInfluences[m.idx] = Math.min(1, v * m.w); });
      this.blinkMorphs.forEach(m => { m.mesh.morphTargetInfluences[m.idx] = 1 - blink; });
      // two-pose vertex blend (closed <-> open) for rigless lip-sync
      if (this.blendActive && Math.abs(v - this.lastBlendV) > 0.004){
        this.lastBlendV = v;
        const arr = this.blendAttr.array, op = this.openPositions, cl = this.closedPositions, n = arr.length;
        for (let i = 0; i < n; i++) arr[i] = cl[i] + (op[i] - cl[i]) * v;
        this.blendAttr.needsUpdate = true;
      }
      // procedural jaw: closed-source opens DOWN on speech; open-source closes UP at rest
      if (this.proceduralJaw && !this.blendActive){
        const vv = Math.max(0, Math.min(1, v));
        let theta;
        if (this.jawMode === 'close'){
          const rest = (this.props.jawCloseScale != null ? this.props.jawCloseScale : 1) * (this.jawTravel != null ? this.jawTravel : this.jawParams.closeRest);
          theta = -rest * (1 - vv);   // up-rotation closes the lips at rest; relaxes toward the open pose on speech
        } else {
          const openMax = this.props.jawStrength != null ? this.props.jawStrength : this.jawParams.openMax;
          theta = openMax * vv;       // down-rotation opens the mouth on speech
        }
        if (Math.abs(theta - this.lastJawAngle) > 0.0015){
          this.lastJawAngle = theta;
          const pos = this.primaryMesh.geometry.attributes.position;
          const arr = pos.array, base = this.openPositions, Hy = this.jawHinge.y, Hz = this.jawHinge.z;
          const ca = Math.cos(theta), sa = Math.sin(theta);
          const idxs = this.jawIdx, ws = this.jawW, m = idxs.length;
          for (let k = 0; k < m; k++){
            const i = idxs[k], w = ws[k], b = i * 3;
            const by = base[b + 1], bz = base[b + 2];
            const dy = by - Hy, dz = bz - Hz;
            const ry = Hy + (dy * ca - dz * sa);
            const rz = Hz + (dy * sa + dz * ca);
            arr[b + 1] = by + (ry - by) * w;
            arr[b + 2] = bz + (rz - bz) * w;
          }
          pos.needsUpdate = true;
        }
        if (this.tongue && this.jawMode === 'close' && this.mouthAnchor){
          const a = this.mouthAnchor, op = vv;        // 0 = lips sealed, 1 = native open pose
          this.tongue.visible = this.props.showTongue !== false && !this.state.tongueHidden; // always backs the opening → hides the model's baked cyan interior
          this.tongue.position.y = this.tongueBase.y + op * a.h * 0.012; // rides up a touch as it opens
          this.tongue.position.z = this.tongueBase.z + op * a.d * 0.012; // small forward shift, stays well inside
        }
      }
    } else {
      // placeholder mouth scale
      let mouthTarget = 0.12;
      if (phase === 'talking') mouthTarget = 0.12 + amp * 0.9;
      else if (phase === 'listening') mouthTarget = 0.14 + 0.03 * Math.sin(t * 4);
      this.mouthOpen += (mouthTarget - this.mouthOpen) * 0.4;
      this.mouth.scale.set(0.34, this.mouthOpen, 0.16);
      this.eyes.forEach(g => { g.scale.y = blink; g.position.y = g.userData.baseY + this.eyeLook; });
      this.brows.forEach(b => { b.position.y = b.userData.baseY + this.browRaise; });
    }

    // ---- per-status head motion + lighting ----
    let rx = 0, ry = 0, rz = 0, eyeUp = 0, browT = 0;
    let bobAmp = 0.03, bobFreq = 1.4, breathFreq = 1.4, breathAmp = 0.006;
    let lightMul = 1, tint = this.props.accentColor || '#7aa2ff';
    switch (phase){
      case 'talking':
        rx = -amp * 0.06; ry = Math.sin(t * 0.45) * 0.05; browT = amp * 0.05;
        lightMul = 1.05; tint = '#9fe6c0'; break;
      case 'listening':
        rx = 0.12; ry = Math.sin(t * 0.5) * 0.05; browT = 0.03;
        lightMul = 1 + 0.18 * Math.sin(t * 3); break;
      case 'thinking':
        rz = 0.14; rx = -0.06; ry = 0.12 + Math.sin(t * 0.6) * 0.05; eyeUp = 0.05; browT = -0.025;
        lightMul = 0.9 + 0.15 * Math.sin(t * 1.6); tint = '#e0a85c'; break;
      case 'working':
        ry = Math.sin(t * 2.2) * 0.17; rx = Math.sin(t * 4.4) * 0.025;
        bobAmp = 0.018; bobFreq = 4.4; lightMul = 1.05 + 0.22 * Math.sin(t * 5); tint = '#4cc4e0'; break;
      case 'waiting':
        ry = Math.sin(t * 0.28) * 0.09; rz = Math.sin(t * 0.4) * 0.05; rx = 0.02;
        breathFreq = 1.0; bobAmp = 0.022; lightMul = 0.82; tint = '#9aa5bb'; break;
      case 'sleeping':
        rx = 0.22 + Math.sin(t * 0.6) * 0.05; ry = Math.sin(t * 0.3) * 0.03;
        breathFreq = 0.7; breathAmp = 0.014; bobAmp = 0.05; bobFreq = 0.7;
        lightMul = 0.45; tint = '#5b6680'; break;
      case 'finished':
        rx = -0.1 + Math.sin(t * 1.2) * 0.02; ry = Math.sin(t * 0.5) * 0.04;
        lightMul = 1.3; tint = '#46d27f'; break;
      case 'error':
        ry = Math.sin(t * 9) * 0.1; rx = 0.05;
        lightMul = 0.7 + 0.3 * (0.5 + 0.5 * Math.sin(t * 12)); tint = '#e0655f'; break;
      default:
        ry = Math.sin(t * 0.4) * 0.1; break;
    }
    this.eyeLook += (eyeUp - this.eyeLook) * 0.1;
    this.browRaise += (browT - this.browRaise) * 0.12;

    const ag = this.modelLoaded ? this.modelGroup : this.headGroup;
    const rk = this.modelLoaded ? 0.6 : 1; // gentler for real models
    ag.rotation.x += (rx * rk - ag.rotation.x) * 0.08;
    ag.rotation.y += (ry * rk - ag.rotation.y) * 0.06;
    ag.rotation.z += (rz * rk - ag.rotation.z) * 0.08;
    ag.position.y = Math.sin(t * bobFreq) * bobAmp;
    if (!this.modelLoaded){
      const breath = 1 + Math.sin(t * breathFreq) * breathAmp;
      ag.scale.set(breath, breath, breath);
    }
    if (this.accentLight){
      if (!this._tintCol) this._tintCol = new THREE.Color();
      this._tintCol.set(tint);
      this.accentLight.color.lerp(this._tintCol, 0.08);
      this.accentLight.intensity += (1.1 * lightMul - this.accentLight.intensity) * 0.1;
    }

    let rScale = 1, rEmis = 0.45;
    if (phase === 'listening'){ rScale = 1 + 0.035 * Math.sin(t * 3); rEmis = 0.6 + 0.3 * Math.sin(t * 3); }
    else if (phase === 'thinking'){ this.ring.rotation.z += 0.035; rEmis = 0.7; }
    else if (phase === 'talking'){ rScale = 1 + amp * 0.06; rEmis = 0.5 + amp * 0.8; }
    else rEmis = 0.4 + 0.06 * Math.sin(t * 1.5);
    this.ring.scale.set(rScale, rScale, 1);
    this.ring.material.emissiveIntensity = rEmis;

    // swap to the dedicated sleeping mesh when one is loaded
    const sleepingNow = phase === 'sleeping' && this.sleepLoaded;
    if (this.sleepGroup){
      this.sleepGroup.visible = sleepingNow;
      if (sleepingNow){
        this.sleepGroup.rotation.y = Math.sin(t * 0.3) * 0.04;
        this.sleepGroup.position.y = Math.sin(t * 0.7) * 0.02;
      }
    }
    if (this.modelGroup && this.modelLoaded) this.modelGroup.visible = !sleepingNow;

    this.renderer.render(this.scene, this.camera);
  }

  /* ---------- state machine ---------- */
  setPhase(p){ this.phase = p; this.setState({ phase: p }); }
  setStatus(key){
    // manual override (for testing) — freezes the auto-cycle and holds the chosen status
    this.manual = true;
    this.timers.forEach(clearTimeout); this.timers = [];
    this.intervals.forEach(clearInterval); this.intervals = [];
    this.cycleActive = false;
    if (key === 'talking' && this.clock) this.speakStart = this.clock.getElapsedTime();
    this.phase = key;
    this.setState({ phase: key, manualStatus: key, captionText: '' });
  }
  resumeAuto(){
    this.manual = false;
    this.setState({ manualStatus: null });
    this.setPhase('idle');
    this.startCycle();
  }
  startCycle(){
    if (this.cycleActive || this.manual) return;
    this.cycleActive = true;
    this.setPhase('listening');
    this.timers.push(setTimeout(() => this.toThinking(), 2300));
  }
  toThinking(){ this.setPhase('thinking'); this.timers.push(setTimeout(() => this.toSpeaking(), 1500)); }
  toSpeaking(){
    this.setPhase('talking');
    this.speakStart = this.clock.getElapsedTime();
    const words = this.sentence.split(' ');
    const per = 300; let n = 0;
    const iv = setInterval(() => {
      n++;
      this.setState({ captionText: words.slice(0, n).join(' ') });
      if (n >= words.length) clearInterval(iv);
    }, per);
    this.intervals.push(iv);
    this.timers.push(setTimeout(() => this.endCycle(), words.length * per + 900));
  }
  endCycle(){
    this.cycleActive = false;
    this.setPhase('idle');
    this.timers.push(setTimeout(() => this.setState({ captionText: '' }), 700));
    if (!this.manual && this.props.autoLoop !== false) this.timers.push(setTimeout(() => this.startCycle(), 3200));
  }

  renderVals(){
    const phase = this.state.phase;
    const accent = this.props.accentColor || '#7aa2ff';
    const sdef = this.STATUSES.find(s => s.key === phase) || this.STATUSES[0];
    const manual = this.state.manualStatus;
    return {
      containerRef: this.containerRef,
      canvasRef: this.canvasRef,
      fileRef: this.fileRef,
      sleepFileRef: this.sleepFileRef,
      closedRef: this.closedRef,
      blendStatus: this.state.blendError || this.state.blendStatus,
      blendColor: this.state.blendError ? '#e07a7a' : '#6fc99a',
      onPickClosed: () => this.onPickClosed(),
      onClosedFile: (e) => this.handleClosedFile(e.target.files && e.target.files[0]),
      stateLabel: phase === 'idle' ? 'Tap to talk' : sdef.label,
      stateColor: sdef.color,
      settingsStatusLabel: sdef.label,
      settingsStatusColor: sdef.color,
      statusButtons: this.STATUSES.map(s => ({
        key: s.key, label: s.label, color: s.color,
        bg: manual === s.key ? 'rgba(255,255,255,0.16)' : 'rgba(255,255,255,0.04)',
        bd: manual === s.key ? s.color : 'rgba(255,255,255,0.1)',
        onClick: () => this.setStatus(s.key)
      })),
      autoBg: manual == null ? 'rgba(122,162,255,0.22)' : 'rgba(255,255,255,0.04)',
      onAuto: () => this.resumeAuto(),
      hint: phase === 'idle' ? 'Tap the mic to start' : sdef.hint,
      captionText: this.state.captionText,
      showCaptions: !!this.state.captionText,
      isListening: phase === 'listening',
      loadingModel: this.state.loadingModel,
      showDrop: this.state.showDrop,
      modelStatus: this.state.loadError || this.state.modelName,
      statusColor: this.state.loadError ? '#e07a7a' : '#8b94a8',
      onTalk: () => { if (this.phase === 'idle') this.startCycle(); },
      onPickFile: () => this.onPickFile(),
      onTongueBlack: () => this.setTongueColor('#1c1c1c'),
      onTongueGold: () => this.setTongueColor('#d4a83a'),
      onTonguePink: () => this.setTongueColor('#bf5566'),
      onTongueRed: () => this.setTongueColor('#c0303a'),
      ringBlack: (this.state.tongueColor || this.props.tongueColor || '#bf5566').toLowerCase() === '#1c1c1c' ? '#ffffff' : 'rgba(255,255,255,0.22)',
      ringGold: (this.state.tongueColor || this.props.tongueColor || '#bf5566').toLowerCase() === '#d4a83a' ? '#ffffff' : 'rgba(255,255,255,0.22)',
      ringPink: (this.state.tongueColor || this.props.tongueColor || '#bf5566').toLowerCase() === '#bf5566' ? '#ffffff' : 'rgba(255,255,255,0.22)',
      ringRed: (this.state.tongueColor || this.props.tongueColor || '#bf5566').toLowerCase() === '#c0303a' ? '#ffffff' : 'rgba(255,255,255,0.22)',
      onTongueTeal: () => this.setTongueColor('#5cd1c8'),
      ringTeal: (this.state.tongueColor || this.props.tongueColor || '#bf5566').toLowerCase() === '#5cd1c8' ? '#ffffff' : 'rgba(255,255,255,0.22)',
      tonguePanelOpen: this.state.tonguePanelOpen,
      onToggleTonguePanel: () => this.setState(s => ({ tonguePanelOpen: !s.tonguePanelOpen })),
      tongueChevron: this.state.tonguePanelOpen ? '\u25be' : '\u25b8',
      settingsOpen: this.state.settingsOpen,
      onToggleSettings: () => this.setState(s => ({ settingsOpen: !s.settingsOpen })),
      settingsChevron: this.state.settingsOpen ? '\u25be' : '\u25b8',
      tongueVisible: !this.state.tongueHidden,
      tongueHideLabel: this.state.tongueHidden ? 'Show' : 'Hide',
      onToggleTongue: () => this.setState(s => ({ tongueHidden: !s.tongueHidden })),
      onFile: (e) => this.handleFile(e.target.files && e.target.files[0]),
      onPickSleep: () => { if (this.sleepFileRef.current) this.sleepFileRef.current.click(); },
      onSleepFile: (e) => this.handleSleepFile(e.target.files && e.target.files[0]),
      sleepStatus: this.state.sleepName ? ('\uD83D\uDE34 ' + this.state.sleepName) : 'none \u00b7 falls back to motion',
      onDragOver: (e) => this.onDragOver(e),
      onDragLeave: (e) => this.onDragLeave(e),
      onDrop: (e) => this.onDrop(e)
    };
  }
}
