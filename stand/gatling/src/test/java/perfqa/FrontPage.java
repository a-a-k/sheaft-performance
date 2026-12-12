package perfqa;

import io.gatling.javaapi.core.*;
import java.io.*;
import java.nio.file.*;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.atomic.AtomicLong;
import static io.gatling.javaapi.core.CoreDsl.*;
import static io.gatling.javaapi.http.HttpDsl.*;

public class FrontPage extends Simulation {
    private final AtomicLong origin = new AtomicLong();
    private final BufferedWriter records;

    private synchronized void record(long start, long stop, boolean ok, int phase, int statusCode) {
        try {
            records.write(phase + "\t" + (start-origin.get())/1000 + "\t" + (stop-start)/1000 + "\t" + (ok ? 1 : 0) + "\t" + statusCode + "\n");
        } catch (IOException error) {
            throw new UncheckedIOException(error);
        }
    }

    public FrontPage() throws IOException {
        records = Files.newBufferedWriter(Path.of(System.getenv("PERF_LOG")));
        String[] rates = System.getenv("PERF_RATES").split(",");
        int seconds = Integer.parseInt(System.getenv("PERF_SECONDS"));
        int gap = Integer.parseInt(System.getenv("PERF_GAP"));
        boolean ramp = "true".equals(System.getenv("NINE_RAMP"));
        var populations = new ArrayList<PopulationBuilder>();
        for (int i=0; i<rates.length; ++i) {
            final int phase = i;
            var users = scenario("level-" + i)
                .exec(s -> {
                    long start = System.nanoTime();
                    if (origin.compareAndSet(0,start)) {
                        try {
                            Files.writeString(Path.of(System.getenv("PERF_LOG") + ".origin"),
                                Long.toString(System.currentTimeMillis()));
                        } catch(IOException error) { throw new UncheckedIOException(error); }
                    }
                    return s.set("started",start);
                })
                .exec(http("front-page").get("/").requestTimeout(Duration.ofSeconds(10))
                    .check(status().saveAs("statusCode"), status().is(200)))
                .exec(s -> {
                    record(s.getLong("started"),System.nanoTime(),!s.isFailed(),phase,
                        s.contains("statusCode") ? s.getInt("statusCode") : 0);
                    return s;
                });
            if (ramp) {
                var steps = new ArrayList<OpenInjectionStep>();
                for (String raw : rates) {
                    int n = Integer.parseInt(raw);
                    if (n == 0) steps.add(nothingFor(Duration.ofSeconds(1)));
                    else steps.add(constantUsersPerSec(n).during(Duration.ofSeconds(1)));
                }
                populations.add(users.injectOpen(steps));
                break;
            }
            populations.add(users.injectOpen(nothingFor(Duration.ofSeconds((long)i*(seconds+gap))),
                constantUsersPerSec(Double.parseDouble(rates[i])).during(Duration.ofSeconds(seconds))));
        }
        setUp(populations).protocols(http.baseUrl("http://127.0.0.1:18080")
            .disableCaching().disableFollowRedirect().disableWarmUp().shareConnections());
    }

    @Override
    public void after() {
        try { records.close(); } catch(IOException error) { throw new UncheckedIOException(error); }
    }
}
