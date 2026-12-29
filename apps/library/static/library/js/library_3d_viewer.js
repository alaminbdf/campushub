/**
 * Interactive Three.js 3D University Library Seat Viewer
 * Loads university_library_exact.glb (318 individually addressable seat nodes)
 * and renders live reservation statuses:
 *   - available (emerald)
 *   - occupied  (red — allocated or closed)
 *   - reserved  (amber — waiting / pending group consent)
 *   - yours     (blue — current user's allocation)
 *   - selected  (cyan pulsing halo)
 */

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";

const STATUS_COLORS = {
  available: 0x10b981,
  occupied: 0xef4444,
  reserved: 0xf59e0b,
  yours: 0x2563eb,
  selected: 0x06b6d4,
  hover: 0x38bdf8,
};

const STATUS_LABELS = {
  available: "AVAILABLE",
  occupied: "ALLOCATED / CLOSED",
  reserved: "WAITING (HELD)",
  yours: "YOUR ALLOCATION",
};

// Hall-relative world labels matching the exact library floorplan (OX = -18.3, OZ = -10.3)
const ZONE_ANCHORS = [
  { text: "Reception", x: -16.0, y: 1.9, z: -8.3, cls: "accent-orange" },
  { text: "Main Door", x: -18.0, y: 2.3, z: -4.7, cls: "accent-green" },
  { text: "Table I (18)", x: -9.9, y: 1.5, z: -8.05, cls: "" },
  { text: "Table J (42)", x: 0.8, y: 1.5, z: -8.05, cls: "" },
  { text: "Table H (66)", x: -2.7, y: 1.5, z: -4.05, cls: "" },
  { text: "E (6)", x: -14.77, y: 1.5, z: -0.6, cls: "" },
  { text: "Pillar 1", x: -10.55, y: 3.1, z: -0.6, cls: "accent-orange" },
  { text: "F (12)", x: -5.79, y: 1.5, z: -0.6, cls: "" },
  { text: "Pillar 2", x: -1.05, y: 3.1, z: -0.6, cls: "accent-orange" },
  { text: "G (12)", x: 3.71, y: 1.5, z: -0.6, cls: "" },
  { text: "Pillar 3", x: 8.45, y: 3.1, z: -0.6, cls: "accent-orange" },
  { text: "A (18)", x: -13.11, y: 1.5, z: 3.25, cls: "" },
  { text: "B (18)", x: -6.81, y: 1.5, z: 3.25, cls: "" },
  { text: "C (18)", x: -0.51, y: 1.5, z: 3.25, cls: "" },
  { text: "D (12)", x: 4.86, y: 1.5, z: 3.25, cls: "" },
  { text: "Carrels 1 (16)", x: -12.66, y: 1.9, z: 7.55, cls: "accent-blue" },
  { text: "Carrels 2 (16)", x: -5.16, y: 1.9, z: 7.55, cls: "accent-blue" },
  { text: "Carrels 3 (16)", x: 2.34, y: 1.9, z: 7.55, cls: "accent-blue" },
  { text: "K (18)", x: 10.8, y: 1.5, z: -5.5, cls: "" },
  { text: "L (18)", x: 13.8, y: 1.5, z: -5.5, cls: "" },
];

// Camera focus centers per Seating Area slug
const ZONE_CAMERA_FOCUS = {
  "table-a": { pos: [-13.1, 10.5, 11.5], target: [-13.1, 0.4, 3.25] },
  "table-b": { pos: [-6.8, 10.5, 11.5], target: [-6.8, 0.4, 3.25] },
  "table-c": { pos: [-0.5, 10.5, 11.5], target: [-0.5, 0.4, 3.25] },
  "table-d": { pos: [4.9, 10.5, 11.5], target: [4.9, 0.4, 3.25] },
  "table-e": { pos: [-14.8, 10.5, 7.5], target: [-14.8, 0.4, -0.6] },
  "table-f": { pos: [-5.8, 10.5, 7.5], target: [-5.8, 0.4, -0.6] },
  "table-g": { pos: [3.7, 10.5, 7.5], target: [3.7, 0.4, -0.6] },
  "table-h": { pos: [-2.7, 14.5, 7.5], target: [-2.7, 0.4, -4.05] },
  "table-i": { pos: [-9.9, 11.5, 1.5], target: [-9.9, 0.4, -8.05] },
  "table-j": { pos: [0.8, 13.5, 2.5], target: [0.8, 0.4, -8.05] },
  "table-k": { pos: [10.8, 11.5, 3.5], target: [10.8, 0.4, -5.5] },
  "table-l": { pos: [13.8, 11.5, 3.5], target: [13.8, 0.4, -5.5] },
  "carrel-1": { pos: [-12.7, 10.5, 15.5], target: [-12.7, 0.4, 7.55] },
  "carrel-2": { pos: [-5.2, 10.5, 15.5], target: [-5.2, 0.4, 7.55] },
  "carrel-3": { pos: [2.3, 10.5, 15.5], target: [2.3, 0.4, 7.55] },
  "pillar-1": { pos: [-10.5, 10.5, 7.5], target: [-10.5, 0.5, -0.6] },
  "pillar-2": { pos: [-1.0, 10.5, 7.5], target: [-1.0, 0.5, -0.6] },
  "pillar-3": { pos: [8.4, 10.5, 7.5], target: [8.4, 0.5, -0.6] },
};

const PRESET_ISO = { pos: [0.0, 23.5, 22.5], target: [0.0, 0.2, 0.5] };
const PRESET_TOP = { pos: [0.0, 36.5, 0.01], target: [0.0, 0.0, 0.0] };

export function initLibrary3DViewer(config) {
  const host = document.getElementById("threeCanvasHost");
  const viewport = document.getElementById("isoViewport");
  const loaderOverlay = document.getElementById("loader3dOverlay");
  const loaderText = document.getElementById("loader3dText");
  const labelsLayer = document.getElementById("zoneLabelsLayer");
  const tooltipEl = document.getElementById("isoTooltip");

  if (!host) return null;

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0xeaf0f7);

  const camera = new THREE.PerspectiveCamera(
    42,
    Math.max(1, host.clientWidth) / Math.max(1, host.clientHeight),
    0.2,
    180
  );
  camera.position.set(...PRESET_ISO.pos);

  const renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "high-performance" });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(host.clientWidth, host.clientHeight);
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.08;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  host.appendChild(renderer.domElement);

  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.maxPolarAngle = Math.PI * 0.475;
  controls.minDistance = 4.5;
  controls.maxDistance = 58.0;
  controls.target.set(...PRESET_ISO.target);
  controls.update();

  // Studio architectural lighting
  const hemiLight = new THREE.HemisphereLight(0xffffff, 0xcbd5e1, 1.15);
  hemiLight.position.set(0, 28, 0);
  scene.add(hemiLight);

  const sunLight = new THREE.DirectionalLight(0xfff9f0, 1.35);
  sunLight.position.set(16, 30, 18);
  sunLight.castShadow = true;
  sunLight.shadow.mapSize.set(1024, 1024);
  sunLight.shadow.camera.near = 4;
  sunLight.shadow.camera.far = 75;
  sunLight.shadow.camera.left = -24;
  sunLight.shadow.camera.right = 24;
  sunLight.shadow.camera.top = 18;
  sunLight.shadow.camera.bottom = -18;
  sunLight.shadow.bias = -0.0006;
  scene.add(sunLight);

  const fillLight = new THREE.DirectionalLight(0xdbeafe, 0.52);
  fillLight.position.set(-18, 16, -14);
  scene.add(fillLight);

  // Subtle architectural ground shadow catcher pad
  const groundPlane = new THREE.Mesh(
    new THREE.PlaneGeometry(120, 120),
    new THREE.MeshStandardMaterial({ color: 0xe6edf5, roughness: 0.95, metalness: 0.0 })
  );
  groundPlane.rotation.x = -Math.PI / 2;
  groundPlane.position.y = -0.23;
  groundPlane.receiveShadow = true;
  scene.add(groundPlane);

  // Shared materials for fast 60 FPS status updates across 318 seats
  const beaconGeo = new THREE.CylinderGeometry(0.15, 0.15, 0.055, 16);
  const stemGeo = new THREE.CylinderGeometry(0.018, 0.018, 0.18, 8);
  const beaconMats = {};
  const dimBeaconMats = {};
  const chairTintMats = {};

  for (const [key, hex] of Object.entries(STATUS_COLORS)) {
    beaconMats[key] = new THREE.MeshStandardMaterial({
      color: hex,
      emissive: hex,
      emissiveIntensity: key === "selected" || key === "yours" ? 0.55 : 0.28,
      roughness: 0.3,
      metalness: 0.1,
    });
    dimBeaconMats[key] = new THREE.MeshStandardMaterial({
      color: hex,
      transparent: true,
      opacity: 0.15,
      roughness: 0.6,
    });
    chairTintMats[key] = new THREE.MeshStandardMaterial({
      color: hex,
      emissive: hex,
      emissiveIntensity: key === "selected" ? 0.35 : 0.14,
      roughness: 0.42,
      metalness: 0.08,
    });
  }
  const stemMat = new THREE.MeshStandardMaterial({
    color: 0xffffff,
    transparent: true,
    opacity: 0.72,
    roughness: 0.4,
  });

  // Animated cyan selection ring floating above selected seat
  const selectRingMesh = new THREE.Mesh(
    new THREE.RingGeometry(0.24, 0.37, 28),
    new THREE.MeshBasicMaterial({
      color: 0x06b6d4,
      side: THREE.DoubleSide,
      transparent: true,
      opacity: 0.9,
    })
  );
  selectRingMesh.rotation.x = -Math.PI / 2;
  selectRingMesh.visible = false;
  scene.add(selectRingMesh);

  // State registries
  const seatRegistry = new Map(); // seatCode -> { seat, node, origMaterials, beacon, stem, pos }
  const pickableMeshes = [];
  let ceilingNode = null;
  let ceilingVisible = false;
  let labelsVisible = true;
  let hoveredCode = null;
  let modelReady = false;

  // Smooth camera glide target
  let camAnim = null;

  function glideCamera(posArr, targetArr) {
    camAnim = {
      startPos: camera.position.clone(),
      endPos: new THREE.Vector3(...posArr),
      startTarget: controls.target.clone(),
      endTarget: new THREE.Vector3(...targetArr),
      t: 0,
    };
  }

  // Build floating 2D HTML label elements for 3D zone anchors
  const labelElems = [];
  if (labelsLayer) {
    ZONE_ANCHORS.forEach((a) => {
      const el = document.createElement("div");
      el.className = `zone-tag-3d ${a.cls}`.trim();
      el.textContent = a.text;
      labelsLayer.appendChild(el);
      labelElems.push({ el, pos: new THREE.Vector3(a.x, a.y, a.z) });
    });
  }

  function updateZoneLabelPositions() {
    if (!labelsLayer) return;
    labelsLayer.style.display = labelsVisible ? "block" : "none";
    if (!labelsVisible) return;
    const w = host.clientWidth;
    const h = host.clientHeight;
    const proj = new THREE.Vector3();
    for (const item of labelElems) {
      proj.copy(item.pos).project(camera);
      if (proj.z > 1.0) {
        item.el.style.display = "none";
        continue;
      }
      const x = (proj.x * 0.5 + 0.5) * w;
      const y = (-proj.y * 0.5 + 0.5) * h;
      if (x < -40 || x > w + 40 || y < 38 || y > h - 42) {
        item.el.style.display = "none";
      } else {
        item.el.style.display = "block";
        item.el.style.left = `${x.toFixed(1)}px`;
        item.el.style.top = `${y.toFixed(1)}px`;
      }
    }
  }

  // Load the exact GLB model
  if (loaderText) loaderText.textContent = "Downloading 3D library model...";
  const loader = new GLTFLoader();
  loader.load(
    config.modelUrl,
    (gltf) => {
      if (loaderText) loaderText.textContent = "Preparing 318 interactive seats...";
      const root = gltf.scene;
      root.traverse((obj) => {
        if (obj.isMesh) {
          const isSeatMesh = obj.parent && obj.parent.name && obj.parent.name.startsWith("Seat_");
          obj.castShadow = !isSeatMesh && !(obj.material && obj.material.transparent);
          obj.receiveShadow = true;
        }
        if (obj.name === "Ceiling_Cutaway") {
          ceilingNode = obj;
          obj.visible = false;
        }
      });
      scene.add(root);

      // Index glTF seat nodes by node name
      const glbNodeMap = new Map();
      root.traverse((obj) => {
        if (obj.name && obj.name.startsWith("Seat_")) {
          glbNodeMap.set(obj.name, obj);
        }
      });

      const seatsList = config.getSeats();
      const beaconsGroup = new THREE.Group();
      beaconsGroup.name = "SeatStatusBeacons";
      scene.add(beaconsGroup);

      seatsList.forEach((seat) => {
        const node = seat.glbNode ? glbNodeMap.get(seat.glbNode) : null;
        let worldPos = null;
        const origMaterials = [];

        if (node) {
          worldPos = new THREE.Vector3();
          node.getWorldPosition(worldPos);
          node.traverse((child) => {
            if (child.isMesh) {
              child.userData.seatCode = seat.code;
              origMaterials.push({ mesh: child, material: child.material });
              pickableMeshes.push(child);
            }
          });
        } else if (Array.isArray(seat.pos3d) && seat.pos3d.length === 3) {
          worldPos = new THREE.Vector3(seat.pos3d[0], seat.pos3d[1], seat.pos3d[2]);
        }

        if (!worldPos) return;

        // Floating status beacon above chair backrest
        const beacon = new THREE.Mesh(beaconGeo, beaconMats.available);
        beacon.position.set(worldPos.x, 1.06, worldPos.z);
        beacon.userData.seatCode = seat.code;
        beaconsGroup.add(beacon);
        pickableMeshes.push(beacon);

        const stem = new THREE.Mesh(stemGeo, stemMat);
        stem.position.set(worldPos.x, 0.94, worldPos.z);
        beaconsGroup.add(stem);

        seatRegistry.set(seat.code, {
          seat,
          node,
          origMaterials,
          beacon,
          stem,
          pos: worldPos,
        });
      });

      modelReady = true;
      if (loaderOverlay) loaderOverlay.classList.add("hidden");
      refreshVisuals();
    },
    (xhr) => {
      if (loaderText && xhr.total > 0) {
        const pct = Math.min(100, Math.round((xhr.loaded / xhr.total) * 100));
        loaderText.textContent = `Loading 3D University Library (${pct}%)...`;
      }
    },
    (err) => {
      console.error("Failed to load 3D library GLB:", err);
      if (loaderText) {
        loaderText.textContent = "Could not load 3D model. Check browser console or refresh.";
      }
    }
  );

  // Sync visual colors of all 318 seats from current booking state
  function refreshVisuals() {
    if (!modelReady) return;
    const state = config.getFilterState();
    const selectedSet = new Set(
      Array.isArray(state.selectedCodes) && state.selectedCodes.length
        ? state.selectedCodes
        : (state.selectedCode ? [state.selectedCode] : [])
    );
    let selectedEntry = null;

    seatRegistry.forEach((entry, code) => {
      const baseStatus = config.getSeatStatus(entry.seat);
      const isSelected = selectedSet.has(code);
      const isHovered = code === hoveredCode;
      const effectiveStatus = isSelected ? "selected" : baseStatus;

      const zoneMatch = state.zone === "all" || entry.seat.zone === state.zone;
      const statusMatch =
        state.statusFilter === "all" ||
        baseStatus === state.statusFilter ||
        (isSelected && state.statusFilter === "selected");
      const active = zoneMatch && statusMatch;

      // Beacon appearance
      if (!active) {
        entry.beacon.material = dimBeaconMats[baseStatus] || dimBeaconMats.available;
        entry.beacon.scale.set(0.75, 0.75, 0.75);
        entry.stem.visible = false;
      } else if (isSelected) {
        entry.beacon.material = beaconMats.selected;
        entry.beacon.scale.set(1.42, 1.42, 1.42);
        entry.beacon.position.y = 1.18;
        entry.stem.visible = true;
        selectedEntry = entry;
      } else if (isHovered) {
        entry.beacon.material = beaconMats.hover;
        entry.beacon.scale.set(1.25, 1.25, 1.25);
        entry.beacon.position.y = 1.12;
        entry.stem.visible = true;
      } else {
        entry.beacon.material = beaconMats[baseStatus] || beaconMats.available;
        entry.beacon.scale.set(1.0, 1.0, 1.0);
        entry.beacon.position.y = 1.06;
        entry.stem.visible = true;
      }

      // Chair mesh highlighting:
      // Keep authentic library colors on available seats; tint occupied/reserved/yours/selected/hovered!
      for (const om of entry.origMaterials) {
        if (!active) {
          om.mesh.material = om.material;
        } else if (isSelected) {
          om.mesh.material = chairTintMats.selected;
        } else if (isHovered) {
          om.mesh.material = chairTintMats.hover;
        } else if (baseStatus === "yours" || baseStatus === "occupied" || baseStatus === "reserved") {
          om.mesh.material = chairTintMats[baseStatus];
        } else {
          om.mesh.material = om.material;
        }
      }
    });

    if (selectedEntry) {
      selectRingMesh.visible = true;
      selectRingMesh.position.set(selectedEntry.pos.x, 1.08, selectedEntry.pos.z);
    } else {
      selectRingMesh.visible = false;
    }
  }

  // Raycasting (Hover tooltip + Click-to-select without conflicting with Orbit drag)
  const raycaster = new THREE.Raycaster();
  const pointer = new THREE.Vector2();
  let downX = 0;
  let downY = 0;

  function getHitSeatCode(clientX, clientY) {
    if (!modelReady || pickableMeshes.length === 0) return null;
    const rect = renderer.domElement.getBoundingClientRect();
    pointer.x = ((clientX - rect.left) / rect.width) * 2 - 1;
    pointer.y = -((clientY - rect.top) / rect.height) * 2 + 1;
    raycaster.setFromCamera(pointer, camera);
    const hits = raycaster.intersectObjects(pickableMeshes, false);
    if (hits.length > 0) {
      return hits[0].object.userData.seatCode || null;
    }
    return null;
  }

  function showTooltip(clientX, clientY, seatCode) {
    if (!tooltipEl || !viewport) return;
    const entry = seatRegistry.get(seatCode);
    if (!entry) return;
    const st = config.getSeatStatus(entry.seat);
    const label = STATUS_LABELS[st] || st.toUpperCase();
    const powerTag = entry.seat.hasPower ? " · ⚡ Power" : "";
    tooltipEl.textContent = `${entry.seat.code} · ${entry.seat.zoneName}${powerTag} · ${label}`;
    const vpRect = viewport.getBoundingClientRect();
    tooltipEl.style.left = `${clientX - vpRect.left}px`;
    tooltipEl.style.top = `${clientY - vpRect.top - 8}px`;
    tooltipEl.classList.add("visible");
  }

  function hideTooltip() {
    if (tooltipEl) tooltipEl.classList.remove("visible");
  }

  renderer.domElement.addEventListener("pointerdown", (e) => {
    downX = e.clientX;
    downY = e.clientY;
    camAnim = null; // user took manual control
  });

  renderer.domElement.addEventListener("pointermove", (e) => {
    const code = getHitSeatCode(e.clientX, e.clientY);
    if (code !== hoveredCode) {
      hoveredCode = code;
      host.classList.toggle("seat-hover", Boolean(code));
      refreshVisuals();
    }
    if (code) {
      showTooltip(e.clientX, e.clientY, code);
    } else {
      hideTooltip();
    }
  });

  renderer.domElement.addEventListener("pointerleave", () => {
    if (hoveredCode) {
      hoveredCode = null;
      host.classList.remove("seat-hover");
      refreshVisuals();
    }
    hideTooltip();
  });

  renderer.domElement.addEventListener("pointerup", (e) => {
    const dist = Math.hypot(e.clientX - downX, e.clientY - downY);
    if (dist > 6) return; // Was an orbit/pan drag, not a click
    const code = getHitSeatCode(e.clientX, e.clientY);
    if (code) {
      config.onSelectSeat(code);
    }
  });

  // Resize observer so 3D canvas always fits zero-scroll studio cleanly
  const resizeObserver = new ResizeObserver(() => {
    const w = Math.max(1, host.clientWidth);
    const h = Math.max(1, host.clientHeight);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setSize(w, h);
  });
  resizeObserver.observe(host);

  // Main render loop
  const clock = new THREE.Clock();
  function animate() {
    requestAnimationFrame(animate);
    const dt = Math.min(clock.getDelta(), 0.05);
    const elapsed = clock.elapsedTime;

    if (camAnim) {
      camAnim.t = Math.min(1, camAnim.t + dt * 2.6);
      const ease = 1 - Math.pow(1 - camAnim.t, 3);
      camera.position.lerpVectors(camAnim.startPos, camAnim.endPos, ease);
      controls.target.lerpVectors(camAnim.startTarget, camAnim.endTarget, ease);
      if (camAnim.t >= 1) camAnim = null;
    }

    if (selectRingMesh.visible) {
      const pulse = 1.0 + Math.sin(elapsed * 4.5) * 0.16;
      selectRingMesh.scale.set(pulse, pulse, 1.0);
    }

    controls.update();
    updateZoneLabelPositions();
    renderer.render(scene, camera);
  }
  animate();

  // Public API exposed to booking studio UI controls
  return {
    refreshVisuals,
    setPreset(mode) {
      const isoBtn = document.getElementById("btnViewIso");
      const topBtn = document.getElementById("btnViewTop");
      if (mode === "top") {
        glideCamera(PRESET_TOP.pos, PRESET_TOP.target);
        if (ceilingNode) {
          ceilingVisible = false;
          ceilingNode.visible = false;
          const cb = document.getElementById("btnToggleCeiling");
          if (cb) cb.classList.remove("active");
        }
        if (isoBtn) isoBtn.classList.remove("active");
        if (topBtn) topBtn.classList.add("active");
      } else {
        glideCamera(PRESET_ISO.pos, PRESET_ISO.target);
        if (isoBtn) isoBtn.classList.add("active");
        if (topBtn) topBtn.classList.remove("active");
      }
    },
    toggleCeiling() {
      ceilingVisible = !ceilingVisible;
      if (ceilingNode) ceilingNode.visible = ceilingVisible;
      const btn = document.getElementById("btnToggleCeiling");
      if (btn) btn.classList.toggle("active", ceilingVisible);
    },
    toggleLabels() {
      labelsVisible = !labelsVisible;
      const btn = document.getElementById("btnToggleLabels");
      if (btn) btn.classList.toggle("active", labelsVisible);
      updateZoneLabelPositions();
    },
    zoom(delta) {
      // delta > 0 zooms in, delta < 0 zooms out
      const dir = new THREE.Vector3().subVectors(camera.position, controls.target);
      const scale = delta > 0 ? 0.8 : 1.25;
      dir.multiplyScalar(scale);
      const len = dir.length();
      if (len >= controls.minDistance && len <= controls.maxDistance) {
        camera.position.copy(controls.target).add(dir);
      }
    },
    focusZone(zoneSlug) {
      if (zoneSlug === "all") {
        glideCamera(PRESET_ISO.pos, PRESET_ISO.target);
        return;
      }
      const preset = ZONE_CAMERA_FOCUS[zoneSlug];
      if (preset) {
        glideCamera(preset.pos, preset.target);
      }
    },
    focusSeat(seatCode) {
      const entry = seatRegistry.get(seatCode);
      if (!entry) return;
      const p = entry.pos;
      glideCamera([p.x, 7.2, p.z + 6.8], [p.x, 0.5, p.z]);
    },
  };
}
