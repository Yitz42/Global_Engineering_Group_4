package org.meshlearn.core

import org.meshlearn.core.Html.esc
import java.security.SecureRandom

/**
 * Live questions on the phone, for a talk or a school visit: a port of phonelive.py (hubpresent.py on the hub
 * has the whole story). People who join this phone's hotspot answer on /live with no sign-in. Their answers wait
 * here a few seconds so everyone's go to the hub together in one radio message, and each person sees theirs
 * travel: saved here, on its way by radio, on the presenter's screen.
 */
class Live(
    private val db: Db,
    private val messenger: Messenger,
    private val hubId: () -> String,
    private val words: (Request) -> Strings,
    private val page: (Request, String, String) -> String,
    private val flush: () -> Unit,
) {
    fun routes(app: App) {
        app.add("GET", "/live", ::livePage)
        app.add("POST", "/live", ::liveSubmit)
        app.add("GET", "/api/live") { req -> Response(Json.dumps(status(token(req))).toByteArray(), 200, "application/json") }
    }

    // -- the questions and the answers ---------------------------------------------------

    fun poll(): Map<String, Any?>? = db.one("SELECT value FROM settings WHERE key = 'live_poll'")?.str("value")?.let { Json.parse(it).asMap() }

    private fun questions(poll: Map<String, Any?>): List<Map<String, Any?>> = poll["q"].asList()?.mapNotNull { it.asMap() } ?: emptyList()

    private fun options(q: Map<String, Any?>): List<String> = q["o"].asList()?.map { pyStr(it) } ?: emptyList()

    fun onPoll(p: Map<String, Any?>) {
        val id = p["i"]?.let { pyStr(it) } ?: ""
        if (!ID.matches(id)) return
        val poll: Map<String, Any?> = if (truthy(p["on"])) {
            val qs = cleanQuestions(p["q"])
            if (qs.isEmpty()) return
            linkedMapOf("i" to id, "T" to (p["T"]?.let { pyStr(it) } ?: "").take(TITLE_CHARS), "q" to qs, "on" to true)
        } else {
            val current = poll() ?: return
            if (current["i"] != id) return
            LinkedHashMap(current).apply { put("on", false) }
        }
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('live_poll', ?)", Json.dumps(poll))
    }

    fun answer(token: String, name: String, answers: List<Any?>) {
        val poll = poll() ?: return
        db.execute("INSERT OR REPLACE INTO live_out (token, poll, name, answers, at, msg_id) VALUES (?, ?, ?, ?, ?, NULL)",
            token, poll["i"], name, Json.dumps(answers), Messenger.now())
        if ((db.one("SELECT COUNT(*) AS n FROM live_out WHERE msg_id IS NULL")?.long("n") ?: 0) >= MAX_PEOPLE) flush()
    }

    /** Everyone's answers from the last few seconds, as one radio message for each set of questions. */
    fun flushLive(force: Boolean = false): Long? {
        val rows = db.all("SELECT * FROM live_out WHERE msg_id IS NULL ORDER BY at LIMIT ?", MAX_PEOPLE.toLong())
        if (rows.isEmpty()) return null
        if (!force && rows.size < MAX_PEOPLE && Messenger.now() - (rows[0].double("at") ?: 0.0) < BATCH_S) return null
        var msgId: Long? = null
        for (pollId in rows.map { it.str("poll") }.distinct()) {
            val mine = rows.filter { it.str("poll") == pollId }
            val people = mine.map { r ->
                val person = linkedMapOf<String, Any?>("k" to r.str("token"))
                r.str("name")?.takeIf { it.isNotEmpty() }?.let { person["n"] = it }
                person["a"] = Json.parse(r.str("answers")!!)
                person
            }
            val id = messenger.send(hubId(), Protocol.VOTES, linkedMapOf("i" to pollId, "r" to people))
            msgId = id
            for (r in mine) db.execute("UPDATE live_out SET msg_id = ? WHERE token = ? AND at = ?", id, r.str("token"), r["at"])
        }
        return msgId
    }

    fun status(token: String): Map<String, Any?> {
        val poll = poll()
        val out = linkedMapOf<String, Any?>("poll" to (poll?.get("i") ?: ""), "on" to (poll != null && truthy(poll["on"])), "state" to "none")
        val row = if (token.isEmpty()) null else db.one("SELECT * FROM live_out WHERE token = ?", token)
        if (row == null || poll == null || row.str("poll") != poll["i"]) return out
        val msgId = row.long("msg_id")
        if (msgId == null) {
            out["state"] = "saved"
            out["in"] = maxOf(0.0, (row.double("at") ?: 0.0) + BATCH_S - Messenger.now())
        } else {
            out["state"] = if (messenger.messageStatus(msgId) == "acked") "arrived" else "sent"
        }
        return out
    }

    // -- the page -----------------------------------------------------------------------

    private fun token(req: Request): String = (req.cookies[COOKIE] ?: "").takeIf { TOKEN.matches(it) } ?: ""

    fun livePage(req: Request): Response {
        val w = words(req)
        val token = token(req).ifEmpty { newToken() }
        val poll = poll()
        val st = status(token)
        val how = "<p class='livehow'>${esc(w("live.how"))}</p>"
        val body = when {
            poll == null || !truthy(poll["on"]) ->
                "<h1>${esc(if (poll != null) pyStr(poll["T"]) else w("live.title"))}</h1><div class='card'><p>" +
                    "${esc(if (poll != null) w("live.closed") else w("live.waiting"))}</p></div>$how"
            st["state"] != "none" && req.query["change"].isNullOrEmpty() -> {
                val steps = listOf("live.saved", "live.radio", "live.arrived").joinToString("") { "<li>${esc(w(it))}</li>" }
                "<h1>${esc(pyStr(poll["T"]))}</h1><div class='card'><p><strong>${esc(w("live.thanks"))}</strong></p>" +
                    "<ol class='track' id='track'>$steps</ol>" +
                    "<p class='meta' id='wait' hidden data-t='${esc(w("live.radio_in", "n" to "{n}"))}'></p>" +
                    "<p><a href='/live?change=1'>${esc(w("live.change"))}</a></p></div>$how"
            }
            else -> {
                val mine = db.one("SELECT name, answers FROM live_out WHERE token = ? AND poll = ?", token, poll["i"])
                val before = mine?.str("answers")?.let { Json.parse(it).asList() } ?: emptyList()
                val parts = StringBuilder()
                for ((n, q) in questions(poll).withIndex()) {
                    val value = before.getOrNull(n)
                    val legend = "<legend>${esc(pyStr(q["p"]))}</legend>"
                    val opts = options(q)
                    if (opts.isNotEmpty()) {
                        val chosen = (value as? Number)?.toInt()
                        val html = opts.withIndex().joinToString("") { (j, o) ->
                            "<label class='option${if (chosen == j) " on" else ""}'><input type='radio' name='q$n' value='$j'" +
                                "${if (chosen == j) " checked" else ""}><span class='ltr' aria-hidden='true'>${'A' + j}</span>" +
                                "<span class='otx'>${esc(o)}</span></label>"
                        }
                        parts.append("<fieldset class='q'>$legend<div class='opts'>$html</div></fieldset>")
                    } else {
                        parts.append("<fieldset class='q'>$legend<label for='q$n'>${esc(w("live.words"))}</label>" +
                            "<textarea id='q$n' name='q$n' maxlength='$ANSWER_CHARS' rows='3'>${esc((value as? String) ?: "")}</textarea></fieldset>")
                    }
                }
                val bad = if (!req.query["empty"].isNullOrEmpty()) "<p class='bad' role='alert'>${esc(w("live.none"))}</p>" else ""
                "<h1>${esc(pyStr(poll["T"]))}</h1>$bad<form method='post' action='/live'>" +
                    "<label for='nm'>${esc(w("live.name"))}</label>" +
                    "<input id='nm' name='name' maxlength='$NAME_CHARS' autocomplete='given-name' value='${esc(mine?.str("name") ?: "")}'>" +
                    parts + "<button class='big'>${esc(w("live.send"))}</button></form>$how"
            }
        }
        val html = page(req, w("live.title"), "<style>$LIVE_CSS</style>$body<script>$LIVE_JS</script>")
            .replaceFirst("<body", "<body data-poll='${esc(st["poll"])}' data-on='${if (st["on"] == true) "true" else "false"}'")
        val response = Response(html)
        if (token != token(req)) response.setCookie(COOKIE, token)
        return response
    }

    fun liveSubmit(req: Request): Response {
        val poll = poll()
        val token = token(req)
        if (poll == null || !truthy(poll["on"]) || token.isEmpty()) return Response.redirect("/live")
        val qs = questions(poll)
        val raw = qs.withIndex().map { (n, q) ->
            val value = req.form["q$n"] ?: ""
            if (options(q).isNotEmpty()) value.toLongOrNull() else value
        }
        val answers = cleanAnswers(qs, raw)
        if (answers.all { it == null }) return Response.redirect("/live?change=1&empty=1")
        answer(token, (req.form["name"] ?: "").replace(SPACES, " ").trim().take(NAME_CHARS), answers)
        return Response.redirect("/live")
    }

    companion object {
        const val BATCH_S = 8.0   // how long answers wait for others before going by radio together
        const val MAX_QUESTIONS = 6
        const val MAX_OPTIONS = 6
        const val TITLE_CHARS = 80
        const val PROMPT_CHARS = 160
        const val OPTION_CHARS = 40
        const val ANSWER_CHARS = 140
        const val NAME_CHARS = 30
        const val MAX_PEOPLE = 40   // per radio message
        const val COOKIE = "live"
        private val ID = Regex("^[A-Za-z0-9]{1,12}$")
        private val TOKEN = Regex("^[A-Za-z0-9]{4,16}$")
        private val SPACES = Regex("\\s+")
        private val random = SecureRandom()

        fun newToken(): String = (1..5).joinToString("") { "%02x".format(random.nextInt(256)) }

        /** As hubpresent.clean_questions. */
        fun cleanQuestions(raw: Any?): List<Map<String, Any?>> {
            val out = ArrayList<Map<String, Any?>>()
            for (q in (raw.asList() ?: emptyList()).take(MAX_QUESTIONS)) {
                val m = q.asMap() ?: continue
                val prompt = (m["p"]?.let { pyStr(it) } ?: "").trim()
                if (prompt.isEmpty()) continue
                val opts = (m["o"].asList() ?: emptyList()).map { pyStr(it).trim() }.filter { it.isNotEmpty() }
                    .take(MAX_OPTIONS).map { it.take(OPTION_CHARS) }
                out.add(if (opts.size >= 2) linkedMapOf("p" to prompt.take(PROMPT_CHARS), "o" to opts) else linkedMapOf("p" to prompt.take(PROMPT_CHARS)))
            }
            return out
        }

        /** As hubpresent.clean_answers: the option's number for a choice, the words for the rest, null where unanswered. */
        fun cleanAnswers(questions: List<Map<String, Any?>>, raw: List<Any?>): List<Any?> = questions.withIndex().map { (n, q) ->
            val value = raw.getOrNull(n)
            val opts = q["o"].asList() ?: emptyList()
            if (opts.isNotEmpty()) {
                (value as? Number)?.toLong()?.takeIf { value !is Double && it in 0 until opts.size }
            } else {
                (value as? String)?.replace(SPACES, " ")?.trim()?.take(ANSWER_CHARS)?.takeIf { it.isNotEmpty() }
            }
        }
    }
}

const val LIVE_JS = """(function(){var box=document.getElementById('track');var poll=document.body.getAttribute('data-poll')||'';
var on=document.body.getAttribute('data-on')||'';
document.querySelectorAll('.option input').forEach(function(i){i.addEventListener('change',function(){
 document.querySelectorAll('input[name="'+i.name+'"]').forEach(function(o){o.parentNode.classList.toggle('on',o.checked);});});});
function tick(){fetch('/api/live',{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
 if(d.poll!==poll||String(d.on)!==on){location.href='/live';return;}
 if(box){var steps=box.querySelectorAll('li');var n={saved:1,sent:2,arrived:3}[d.state]||0;
  steps.forEach(function(s,i){s.className=i<n?'done':i===n?'now':'';});
  var w=document.getElementById('wait');if(w){w.hidden=!(d.state==='saved'&&d['in']!=null);
   w.textContent=(w.getAttribute('data-t')||'').replace('{n}',Math.ceil(d['in']||0));}}
}).catch(function(){}).then(function(){setTimeout(tick,2000);});}
setTimeout(tick,1500);})();"""

const val LIVE_CSS = """.track{list-style:none;padding:0;margin:16px 0}.track li{display:flex;gap:12px;align-items:center;padding:10px 0;color:var(--muted)}
.track li::before{content:'';flex:none;width:22px;height:22px;border-radius:50%;border:2px solid var(--line);box-sizing:border-box}
.track li.done{color:var(--ink)}.track li.done::before{background:var(--accent);border-color:var(--accent)}
.track li.now{color:var(--ink);font-weight:600}.track li.now::before{border-color:var(--accent);animation:livepulse 1.2s infinite}
@keyframes livepulse{50%{box-shadow:0 0 0 6px rgba(0,0,0,.08)}}.livehow{color:var(--muted);font-size:15px}"""
