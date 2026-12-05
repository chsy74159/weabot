import React, { useEffect, useRef } from 'react';
import {
  BarController,
  BarElement,
  CategoryScale,
  Chart,
  Filler,
  Legend,
  LinearScale,
  LineController,
  LineElement,
  PointElement,
  Tooltip,
} from 'chart.js';

Chart.register(
  CategoryScale,
  LinearScale,
  PointElement,
  LineElement,
  BarElement,
  LineController,
  BarController,
  Tooltip,
  Legend,
  Filler,
);

interface WeatherDualChartProps {
  points: Array<{
    local_hour: string;
    temp_c: string;
    precip_prob: string;
  }>;
  unit?: 'C' | 'F';
}

export const WeatherDualChart: React.FC<WeatherDualChartProps> = ({ points, unit = 'C' }) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const chartRef = useRef<Chart | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    if (chartRef.current) {
      chartRef.current.destroy();
      chartRef.current = null;
    }
    if (points.length === 0) return;

    const labels = points.map((p) => p.local_hour);
    const temps = points.map((p) => {
      const c = Number(p.temp_c);
      return unit === 'F' ? Number(((c * 9) / 5 + 32).toFixed(1)) : Number(c.toFixed(1));
    });
    const probs = points.map((p) => Number(p.precip_prob));

    chartRef.current = new Chart(canvas, {
      type: 'line',
      data: {
        labels,
        datasets: [
          {
            type: 'line',
            label: `逐小时气温 (°${unit})`,
            data: temps,
            yAxisID: 'yTemp',
            borderColor: '#38bdf8',
            backgroundColor: 'rgba(56, 189, 248, 0.16)',
            borderWidth: 2,
            pointRadius: 2.5,
            pointHoverRadius: 5,
            tension: 0.3,
            fill: true,
          },
          {
            type: 'bar',
            label: '降水概率 (%)',
            data: probs,
            yAxisID: 'yProb',
            backgroundColor: 'rgba(99, 102, 241, 0.35)',
            borderColor: 'rgba(129, 140, 248, 0.7)',
            borderWidth: 1,
            borderRadius: 3,
            barPercentage: 0.55,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: {
            labels: { color: '#cbd5e1', font: { size: 11 } },
          },
          tooltip: {
            backgroundColor: '#0f172a',
            borderColor: '#334155',
            borderWidth: 1,
            titleColor: '#f8fafc',
            bodyColor: '#e2e8f0',
          },
        },
        scales: {
          x: {
            ticks: { color: '#94a3b8', font: { size: 10 }, maxRotation: 0 },
            grid: { color: 'rgba(51, 65, 85, 0.35)' },
          },
          yTemp: {
            type: 'linear',
            position: 'left',
            ticks: { color: '#38bdf8', font: { size: 10 } },
            grid: { color: 'rgba(51, 65, 85, 0.35)' },
            title: { display: true, text: `气温 (°${unit})`, color: '#38bdf8', font: { size: 10 } },
          },
          yProb: {
            type: 'linear',
            position: 'right',
            min: 0,
            max: 100,
            ticks: { color: '#818cf8', font: { size: 10 } },
            grid: { drawOnChartArea: false },
            title: { display: true, text: '降水概率 (%)', color: '#818cf8', font: { size: 10 } },
          },
        },
      },
    });

    return () => {
      if (chartRef.current) {
        chartRef.current.destroy();
        chartRef.current = null;
      }
    };
  }, [points, unit]);

  if (points.length === 0) {
    return (
      <div className="h-56 flex items-center justify-center text-xs text-slate-500">
        暂无今日 Open-Meteo 小时级预报数据，请点击「立即刷新」获取
      </div>
    );
  }

  return (
    <div className="h-60 w-full">
      <canvas ref={canvasRef} />
    </div>
  );
};
