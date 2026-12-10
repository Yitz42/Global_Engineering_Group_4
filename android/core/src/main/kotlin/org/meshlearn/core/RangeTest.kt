package org.meshlearn.core

import java.io.File
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.CopyOnWriteArrayList
import kotlin.math.atan2
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/** Where the phone is, from its GPS. */
data class GeoFix(val lat: Double, val lon: Double, val accuracyM: Double, val atMs: Long)

/** The phone's GPS, as the app gives it (AndroidLocation.kt). */
interface LocationSource {
    fun start() {}
    fun stop() {}
    fun current(): GeoFix?
    /** Why there is no fix, in words for the page; "" when there is one. */
    fun problem(): String = ""
}

/**
 * The range test: how far the radios reach, both ways, and how much they carry at each distance. While it runs the
 * phone pings the hub by radio every [intervalS] seconds with where it is and how far that is from where the test
 * started. The hub answers each ping with [packets] radio packets of data and how strongly it heard the phone
 * (hubrange.py). Every ping, answer, signal and distance goes in a CSV file on the memory card.
 */
class RangeTest(private val messenger: Messenger, private val hubId: () -> String, private val dir: File) {
    class Row(val seq: Int, val sentAt: Double, val fix: GeoFix?, val distM: Double?, val packets: Int, val msgId: Long) {
        @Volatile var backAt: Double? = null
        @Volatile var intact: Boolean? = null
        @Volatile var bytesBack = 0
        @Volatile var here: Signal? = null      // the answer, as this phone's radio heard it
        @Volatile var atHub: Signal? = null     // the ping, as the hub's radio heard it
    }

    @Volatile var location: LocationSource? = null
    @Volatile var running = false
        private set
    @Volatile var intervalS = 30
        private set
    @Volatile var packets = 1
        private set
    @Volatile var origin: GeoFix? = null
        private set
    @Volatile var csvFile: File? = null
        private set
    private val rows = CopyOnWriteArrayList<Row>()
    private var seq = 0
    private val wake = Object()

    @Synchronized
    fun start(intervalS: Int, packets: Int) {
        running = false
        synchronized(wake) { wake.notifyAll() }
        this.intervalS = intervalS.coerceIn(5, 600)
        this.packets = packets.coerceIn(1, 20)
        rows.clear()
        seq = 0
        origin = null
        dir.mkdirs()
        csvFile = File(dir, "range-test-" + SimpleDateFormat("yyyy-MM-dd-HHmm", Locale.ROOT).format(Date()) + ".csv")
        running = true
        location?.start()
        Thread(::loop, "range-test").apply { isDaemon = true; start() }
    }

    fun stop() {
        running = false
        synchronized(wake) { wake.notifyAll() }
        location?.stop()
        write()
    }

    /** "I am at the hub now": distances count from here. */
    fun markStart(): Boolean {
        val fix = location?.current() ?: return false
        origin = fix
        return true
    }

    private fun loop() {
        val firstFixBy = System.currentTimeMillis() + 20_000   // give the GPS a moment before the first ping
        while (running && location?.current() == null && location != null && System.currentTimeMillis() < firstFixBy) Thread.sleep(500)
        while (running) {
            runCatching { ping() }
            synchronized(wake) { if (running) wake.wait(intervalS * 1000L) }
        }
    }

    fun ping(): Row {
        val fix = location?.current()?.takeIf { System.currentTimeMillis() - it.atMs < 30_000 }
        if (origin == null && fix != null) origin = fix
        val dist = fix?.let { f -> origin?.let { distanceM(it, f) } }
        val n = synchronized(this) { ++seq }
        val payload = linkedMapOf<String, Any?>("i" to n, "r" to packets)
        if (fix != null) {
            payload["la"] = Math.round(fix.lat * 1e6) / 1e6
            payload["lo"] = Math.round(fix.lon * 1e6) / 1e6
            payload["ac"] = Math.round(fix.accuracyM * 10) / 10.0
        }
        if (dist != null) payload["dm"] = Math.round(dist * 10) / 10.0
        // Only the newest ping is worth resending; one still waiting for its first try stays (the radio is busy).
        messenger.dropPending(hubId(), Protocol.PING, onlySent = true)
        val row = Row(n, Messenger.now(), fix, dist, packets, messenger.send(hubId(), Protocol.PING, payload))
        rows.add(row)
        write()
        return row
    }

    fun onPong(p: Map<String, Any?>, src: String) {
        val n = (p["i"] as? Number)?.toInt() ?: return
        val row = rows.firstOrNull { it.seq == n } ?: return
        val data = p["d"] as? String ?: ""
        row.bytesBack = data.length
        row.intact = hash(data) == p["h"]
        row.atHub = Signal((p["rs"] as? Number)?.toInt(), (p["sn"] as? Number)?.toDouble())
        row.here = messenger.transport.lastSignal(src)
        row.backAt = Messenger.now()
        write()
    }

    /** What happened to a ping, in a word or two. */
    fun state(row: Row): String {
        val newer = rows.any { it.seq > row.seq }
        return when {
            row.backAt != null && row.intact == false -> "Answer damaged"
            row.backAt != null -> "Answer back"
            messenger.messageStatus(row.msgId) == "acked" -> "Hub heard it"
            messenger.notYetSent(row.msgId) -> "Radio busy"
            newer || Messenger.now() - row.sentAt > maxOf(90.0, intervalS * 2.0) -> "No answer"
            else -> "Waiting"
        }
    }

    fun rows(): List<Row> = rows.toList()

    fun summary(): Map<String, Any?> {
        val all = rows()
        val back = all.filter { it.backAt != null && it.intact != false }
        val heard = all.filter { it.backAt != null || messenger.messageStatus(it.msgId) == "acked" }
        return linkedMapOf(
            "sent" to all.size, "heard" to heard.size, "back" to back.size,
            "farthestHeard" to heard.mapNotNull { it.distM }.maxOrNull(),
            "farthestBack" to back.mapNotNull { it.distM }.maxOrNull(),
        )
    }

    fun json(): Map<String, Any?> {
        val fix = location?.current()
        return linkedMapOf(
            "running" to running, "interval" to intervalS, "packets" to packets, "hub" to hubId(),
            "fix" to fix?.let { mapOf("lat" to it.lat, "lon" to it.lon, "acc" to it.accuracyM, "age" to (System.currentTimeMillis() - it.atMs) / 1000) },
            "origin" to origin?.let { mapOf("lat" to it.lat, "lon" to it.lon) },
            "now" to fix?.let { f -> origin?.let { distanceM(it, f) } },
            "problem" to (location?.problem() ?: "This phone gives MeshLearn no location."),
            "csv" to csvFile?.path, "summary" to summary(),
            "rows" to rows().reversed().take(200).map { r ->
                linkedMapOf("i" to r.seq, "t" to r.sentAt, "dist" to r.distM, "acc" to r.fix?.accuracyM, "packets" to r.packets,
                    "state" to state(r), "rtt" to r.backAt?.let { it - r.sentAt }, "bytes" to r.bytesBack,
                    "rssi" to r.here?.rssi, "snr" to r.here?.snr, "hops" to r.here?.hops, "hubRssi" to r.atHub?.rssi, "hubSnr" to r.atHub?.snr)
            },
        )
    }

    fun csvText(): String {
        val time = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.ROOT)
        fun n(v: Any?) = v?.toString() ?: ""
        return "ping,sent,latitude,longitude,gps_accuracy_m,distance_m,reply_packets,result,round_trip_s,reply_bytes,reply_intact," +
            "rssi_here_dbm,snr_here_db,hops,rssi_at_hub_dbm,snr_at_hub_db\n" + rows().joinToString("") { r ->
                listOf(r.seq, time.format(Date((r.sentAt * 1000).toLong())), r.fix?.lat, r.fix?.lon, r.fix?.accuracyM,
                    r.distM?.let { Math.round(it * 10) / 10.0 }, r.packets, state(r), r.backAt?.let { Math.round((it - r.sentAt) * 10) / 10.0 },
                    if (r.backAt != null) r.bytesBack else null, r.intact, r.here?.rssi, r.here?.snr, r.here?.hops, r.atHub?.rssi, r.atHub?.snr)
                    .joinToString(",") { n(it) } + "\n"
            }
    }

    private fun write() {
        runCatching { csvFile?.writeText(csvText()) }
    }

    companion object {
        /** Metres along the earth's surface between two fixes. */
        fun distanceM(a: GeoFix, b: GeoFix): Double {
            val r = 6_371_000.0
            val p1 = Math.toRadians(a.lat); val p2 = Math.toRadians(b.lat)
            val dp = p2 - p1; val dl = Math.toRadians(b.lon - a.lon)
            val h = sin(dp / 2) * sin(dp / 2) + cos(p1) * cos(p2) * sin(dl / 2) * sin(dl / 2)
            return 2 * r * atan2(sqrt(h), sqrt(1 - h))
        }

        /** The same checksum as hubrange.data_hash. */
        fun hash(data: String): String =
            MessageDigest.getInstance("SHA-256").digest(data.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it.toInt() and 0xFF) }.take(12)
    }
}

/** The range test page's look and its live log, which it fetches from /api/range every two seconds. */
internal val RANGE_CSS = """
.row{display:inline-block;margin:0 8px 8px 0}button.danger{background:#b3261e;border-color:#b3261e;color:#fff}
table{font-size:15px}th,td{white-space:nowrap;padding:6px 8px}td.ok{color:var(--good);font-weight:700}td.bad{color:var(--bad);font-weight:700}
td.mid{color:var(--warn);font-weight:700}#where .stat{font-size:40px}#csv{overflow-wrap:anywhere}
"""

internal val RANGE_JS = """
(function(){
function el(id){return document.getElementById(id)}
function esc(s){return String(s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function m(v){if(v==null)return '–';return v>=1000?(v/1000).toFixed(2)+' km':Math.round(v)+' m'}
function sig(r,s){if(r==null&&s==null)return '–';return (r==null?'':r+' dBm')+(s==null?'':(r==null?'':' · ')+s.toFixed(1)+' dB')}
function card(v,t){return '<div class="card"><div class="stat">'+esc(v)+'</div>'+esc(t)+'</div>'}
function cls(s){return s=='Answer back'?'ok':(s=='No answer'||s=='Answer damaged')?'bad':(s=='Hub heard it'||s=='Radio busy')?'mid':''}
function show(d){
 var w=el('where');
 if(d.fix){
  w.innerHTML='<div class="stat">'+esc(d.origin?m(d.now):'At the start')+'</div><p>'+(d.origin?'from where the test started':'Start the test here, next to the hub laptop')+
   '</p><p class="meta">GPS '+d.fix.lat.toFixed(5)+', '+d.fix.lon.toFixed(5)+' · within '+Math.round(d.fix.acc)+' m · '+d.fix.age+' s ago</p>'+(d.running?'<p class="good">Running: a ping every '+d.interval+' s, answers of '+d.packets+' packet'+(d.packets==1?'':'s')+'</p>':'');
 } else {
  w.innerHTML='<p class="bad">'+esc(d.problem||'No GPS fix yet.')+'</p>'+(d.running?'<p class="good">Running: pings still go out, without a distance</p>':'');
 }
 el('ctl-run').hidden=!d.running;el('ctl-idle').hidden=!!d.running;
 var s=d.summary;
 el('sum').innerHTML=card(s.sent,'pings sent')+card(s.heard,'heard by the hub')+card(s.back,'answers back intact')+card(m(s.farthestBack),'farthest with an answer');
 el('log').tBodies[0].innerHTML=d.rows.map(function(r){
  return '<tr><td>'+r.i+'</td><td>'+new Date(r.t*1000).toLocaleTimeString()+'</td><td>'+m(r.dist)+'</td><td class="'+cls(r.state)+'">'+esc(r.state)+
   (r.state=='Answer back'&&r.bytes>0?' ('+r.bytes+' bytes)':'')+'</td><td>'+(r.rtt==null?'–':r.rtt.toFixed(1)+' s')+'</td><td>'+sig(r.rssi,r.snr)+(r.hops?' · '+r.hops+' hop'+(r.hops==1?'':'s'):'')+
   '</td><td>'+sig(r.hubRssi,r.hubSnr)+'</td></tr>';
 }).join('');
 el('csv').textContent=d.csv?'The whole log is saved on the memory card as '+d.csv:'';
}
function tick(){fetch('/api/range',{cache:'no-store'}).then(function(r){return r.json()}).then(show).catch(function(){})}
tick();setInterval(tick,2000);
})();
"""
