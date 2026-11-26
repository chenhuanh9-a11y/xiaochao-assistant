using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading.Tasks;

// Candidate-grid numerical kernel carried from the historical protocol-2
// experiment. Python still owns refinement, final pose, validation and
// acceptance. This service only proposes candidates.
static class Grid
{
    static int MaxIndexWithin(float scale32, float threshold)
    {
        int lo = 0, hi = 65535, ans = -1;
        while (lo <= hi)
        {
            int mid = (lo + hi) >> 1;
            float distance = (mid * scale32) * .25f;
            if (distance <= threshold)
            {
                ans = mid;
                lo = mid + 1;
            }
            else
            {
                hi = mid - 1;
            }
        }
        return ans;
    }

    public static (object[] Rows, Dictionary<string, double> Stages) Search(
        JsonNode doc,
        ReadOnlyMemory<byte> fieldBytes,
        Func<bool>? shouldCancel = null,
        Action<string, int>? progress = null)
    {
        var clock = Stopwatch.StartNew();
        double previous = 0;
        var stages = new Dictionary<string, double>();

        void ObserveCancellation()
        {
            if (shouldCancel?.Invoke() == true)
                throw new OperationCanceledException("Grid search cancelled.");
        }

        void Stage(string name)
        {
            double now = clock.Elapsed.TotalMilliseconds;
            stages[name] = now - previous;
            previous = now;
        }

        ObserveCancellation();
        float[][] points = doc["points"]!.Deserialize<float[][]>()!;
        double scale = doc["scale"]!.GetValue<double>();
        int width = doc["width"]!.GetValue<int>(), height = doc["height"]!.GetValue<int>();
        bool cancelled = doc["cancelled"]!.GetValue<bool>();
        if (points.Length == 0)
            throw new IndexOutOfRangeException("Production _grid requires nonempty points.");

        ObserveCancellation();
        double[] tx, ty;
        if (doc["prior"] is not null)
        {
            var prior = doc["prior"]!.Deserialize<double[][]>()!;
            tx = Arange(-32, 32.1, 4).Select(v => prior[0][2] + v).ToArray();
            ty = Arange(-32, 32.1, 4).Select(v => prior[1][2] + v).ToArray();
        }
        else
        {
            var xs = points.Select(p => (float)(p[0] / (float)scale)).OrderBy(v => v).ToArray();
            var ys = points.Select(p => (float)(p[1] / (float)scale)).OrderBy(v => v).ToArray();
            float mx = Median(xs), my = Median(ys);
            double stride = Math.Max(3, 5 / scale);
            var ax = Arange(-mx, width - (double)mx + stride, stride, true);
            var ay = Arange(-my, height - (double)my + stride, stride, true);
            if ((long)ax.Length * ay.Length > 350000)
                return ([], stages);
            tx = ax.Select(v => -scale * v).ToArray();
            ty = ay.Select(v => -scale * v).ToArray();
        }

        Stage("axisGenerationMs");
        ObserveCancellation();
        int count = points.Length, nx = tx.Length, ny = ty.Length;
        float scale32 = (float)scale;
        int[][] xx = new int[count][];
        int[][] yy = new int[count][];
        int[] xStarts = new int[count];
        int[] xEnds = new int[count];
        for (int p = 0; p < count; p++)
        {
            ObserveCancellation();
            var xRow = new int[nx];
            var yRow = new int[ny];
            float px = points[p][0], py = points[p][1];
            int firstValid = nx, lastValid = -1;
            for (int x = 0; x < nx; x++)
            {
                int fx = (int)Math.Round((px - tx[x]) / scale32, MidpointRounding.ToEven);
                xRow[x] = fx;
                if ((uint)fx < (uint)width)
                {
                    if (firstValid == nx) firstValid = x;
                    lastValid = x;
                }
            }
            for (int y = 0; y < ny; y++)
                yRow[y] = (int)Math.Round((py - ty[y]) / scale32, MidpointRounding.ToEven);
            xx[p] = xRow;
            yy[p] = yRow;
            xStarts[p] = firstValid;
            xEnds[p] = lastValid + 1;
        }

        int limit3 = MaxIndexWithin(scale32, 3f);
        int limit6 = MaxIndexWithin(scale32, 6f);

        Stage("quantizationMs");
        uint[] totals = new uint[nx * ny];
        ObserveCancellation();
        if (cancelled)
            return ([], stages);

        // Process point 0 first to preserve the progress event contract.
        {
            var field = MemoryMarshal.Cast<byte, ushort>(fieldBytes.Span);
            int[] xRow0 = xx[0], yRow0 = yy[0];
            int xs0 = xStarts[0], xe0 = xEnds[0];
            if (xs0 < xe0)
            {
                for (int y = 0; y < ny; y++)
                {
                    if ((y & 31) == 0) ObserveCancellation();
                    int fy = yRow0[y];
                    if ((uint)fy >= (uint)height) continue;
                    int row = y * nx, fieldRow = fy * width;
                    for (int x = xs0; x < xe0; x++)
                    {
                        ushort distance = field[fieldRow + xRow0[x]];
                        if (distance <= limit6)
                            totals[row + x] += (uint)(distance <= limit3 ? 3 : 1);
                    }
                }
            }
            progress?.Invoke("allPoseScores", 1);
            ObserveCancellation();
        }

        if (count > 1)
        {
            if (ny >= 32 && (long)nx * ny >= 4096)
            {
                Parallel.For(0, ny, (y, loopState) =>
                {
                    if (shouldCancel?.Invoke() == true)
                    {
                        loopState.Stop();
                        return;
                    }
                    var field = MemoryMarshal.Cast<byte, ushort>(fieldBytes.Span);
                    int row = y * nx;
                    for (int p = 1; p < count; p++)
                    {
                        int fy = yy[p][y];
                        if ((uint)fy >= (uint)height) continue;
                        int xs = xStarts[p], xe = xEnds[p];
                        if (xs >= xe) continue;
                        int[] xRow = xx[p];
                        int fieldRow = fy * width;
                        for (int x = xs; x < xe; x++)
                        {
                            ushort distance = field[fieldRow + xRow[x]];
                            if (distance <= limit6)
                                totals[row + x] += (uint)(distance <= limit3 ? 3 : 1);
                        }
                    }
                });
                ObserveCancellation();
            }
            else
            {
                var field = MemoryMarshal.Cast<byte, ushort>(fieldBytes.Span);
                for (int p = 1; p < count; p++)
                {
                    ObserveCancellation();
                    int[] xRow = xx[p], yRow = yy[p];
                    int xs = xStarts[p], xe = xEnds[p];
                    if (xs >= xe) continue;
                    for (int y = 0; y < ny; y++)
                    {
                        int fy = yRow[y];
                        if ((uint)fy >= (uint)height) continue;
                        int row = y * nx, fieldRow = fy * width;
                        for (int x = xs; x < xe; x++)
                        {
                            ushort distance = field[fieldRow + xRow[x]];
                            if (distance <= limit6)
                                totals[row + x] += (uint)(distance <= limit3 ? 3 : 1);
                        }
                    }
                }
            }
        }

        ObserveCancellation();
        double invDenom = 1.0 / (3.0 * count);
        float[] values = new float[totals.Length];
        for (int i = 0; i < totals.Length; i++)
            values[i] = (float)(totals[i] * invDenom);
        Stage("allPoseScoresMs");
        var rows = new List<object>();
        for (int k = 0; k < 8; k++)
        {
            ObserveCancellation();
            int best = 0;
            float bestVal = values[0];
            for (int i = 1; i < values.Length; i++)
            {
                if (values[i] > bestVal)
                {
                    best = i;
                    bestVal = values[i];
                }
            }
            if (bestVal < 0) break;
            int bxIdx = best % nx, byIdx = best / nx;
            double bx = tx[bxIdx], by = ty[byIdx];
            rows.Add(new object[] { (double)bestVal, scale, new double[] { bx, by } });
            // tx and ty are monotonic; only suppress within |dx| < 12, |dy| < 12.
            int yLo = byIdx;
            while (yLo > 0 && Math.Abs(ty[yLo - 1] - by) < 12.0) yLo--;
            int yHi = byIdx;
            while (yHi + 1 < ny && Math.Abs(ty[yHi + 1] - by) < 12.0) yHi++;
            int xLo = bxIdx;
            while (xLo > 0 && Math.Abs(tx[xLo - 1] - bx) < 12.0) xLo--;
            int xHi = bxIdx;
            while (xHi + 1 < nx && Math.Abs(tx[xHi + 1] - bx) < 12.0) xHi++;
            for (int y = yLo; y <= yHi; y++)
            {
                double dy = ty[y] - by;
                double dy2 = dy * dy;
                int row = y * nx;
                for (int x = xLo; x <= xHi; x++)
                {
                    double dx = tx[x] - bx;
                    if (dx * dx + dy2 < 144.0) values[row + x] = -1;
                }
            }
        }

        Stage("basinSuppressionMs");
        ObserveCancellation();
        return (rows.ToArray(), stages);
    }

    static float Median(float[] sorted)
    {
        int n = sorted.Length;
        if (n % 2 == 1) return sorted[n / 2];

        // np.quantile(..., .5) uses NumPy's float32 linear interpolation:
        // for gamma == .5, _lerp takes the b - (b-a)*(1-gamma) branch.
        // The algebraically equivalent (a+b)*.5 rounds differently for some
        // float32 pairs and shifts the global candidate grid.
        float a = sorted[n / 2 - 1], b = sorted[n / 2];
        return b - (b - a) * .5f;
    }

    static double[] Arange(double start, double stop, double step, bool startWasFloat32 = false)
    {
        int n = Math.Max(0, (int)Math.Ceiling((stop - start) / step));
        // NumPy's arange output is double here, but its delta starts from the
        // float32 median used to derive the global search bounds.
        double actualStep = startWasFloat32
            ? (float)((float)((float)start + (float)step) - (float)start)
            : (start + step) - start;
        return Enumerable.Range(0, n)
            .Select(i => i == 0 ? start : start + i * actualStep)
            .ToArray();
    }
}
