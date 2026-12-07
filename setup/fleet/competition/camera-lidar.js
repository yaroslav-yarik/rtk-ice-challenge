const RTK_LIDAR_SECTORS = ["Левый борт", "Слева вперёд", "Вперёд", "Справа вперёд", "Правый борт"];
const RTK_LIDAR_SECTOR_WIDTH = Math.PI / 4;

function rtkLidarSectorRanges(scan) {
  const ranges = Array(RTK_LIDAR_SECTORS.length).fill(Infinity);
  if (!scan?.ranges || !Number.isFinite(scan.angle_min) || !Number.isFinite(scan.angle_increment)
    || !Number.isFinite(scan.range_min) || !Number.isFinite(scan.range_max)) {
    return ranges;
  }
  for (let index = 0; index < scan.ranges.length; index += 1) {
    const range = scan.ranges[index];
    if (!Number.isFinite(range) || range < scan.range_min || range > scan.range_max) {
      continue;
    }
    const angle = scan.angle_min + index * scan.angle_increment;
    // The Pi C1's measured forward direction is pi in its raw laser frame.
    const bearing = Math.atan2(-Math.sin(angle), -Math.cos(angle));
    const sector = Math.round(2 - bearing / RTK_LIDAR_SECTOR_WIDTH);
    if (sector >= 0 && sector < ranges.length) {
      ranges[sector] = Math.min(range, ranges[sector]);
    }
  }
  return ranges;
}

function RtkCameraLidarOverlay({ React, jsx, jsxs }) {
  const [ranges, setRanges] = React.useState();
  React.useEffect(() => {
    let scan;
    let arrivedAt = -Infinity;
    function receive(event) {
      scan = event.detail;
      arrivedAt = performance.now();
    }
    window.addEventListener("rtk-snow-scan", receive);
    const timer = window.setInterval(() => {
      if (document.hidden || performance.now() - arrivedAt > 1200) {
        setRanges(undefined);
      } else {
        setRanges(rtkLidarSectorRanges(scan));
      }
    }, 250);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("rtk-snow-scan", receive);
    };
  }, []);
  return jsxs("aside", {
    "aria-label": "Дальности лидара по направлению шасси",
    style: {
      position: "absolute",
      bottom: 8,
      left: "50%",
      transform: "translateX(-50%)",
      width: "min(96%, 460px)",
      boxSizing: "border-box",
      background: "rgba(16, 29, 38, .92)",
      color: "#f0f7f8",
      padding: "4px 8px 6px",
      borderRadius: 6,
      pointerEvents: "none",
      zIndex: 2,
      font: "11px/1.3 system-ui, sans-serif",
      textAlign: "center",
    },
    children: [
      jsx("div", {
        style: { color: "#b8dddf", marginBottom: 4 },
        children: ranges ? "C1 · расстояния от лидара по секторам шасси" : "C1 · ждём свежий скан",
      }),
      jsx("div", {
        style: { display: "grid", gridTemplateColumns: "repeat(5, minmax(0, 1fr))", gap: 3 },
        children: RTK_LIDAR_SECTORS.map((label, index) => {
          const value = ranges?.[index];
          return jsxs("div", {
            children: [
              jsx("div", { children: label }),
              jsx("strong", { children: Number.isFinite(value) ? value.toFixed(2).replace(".", ",") + " м" : "—" }),
            ],
          }, label);
        }),
      }),
    ],
  });
}
