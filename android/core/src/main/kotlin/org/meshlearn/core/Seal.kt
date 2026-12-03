package org.meshlearn.core

import java.nio.ByteBuffer
import java.security.MessageDigest
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

/** Seals messages with the school's own key; a port of the sealing in protocol.py (the same bytes). */
object Seal {
    const val TAG = 8
    const val KEY_BYTES = 32

    private fun prf(key: ByteArray, data: ByteArray): ByteArray =
        Mac.getInstance("HmacSHA256").apply { init(SecretKeySpec(key, "HmacSHA256")) }.doFinal(data)

    private fun sha256(data: ByteArray): ByteArray = MessageDigest.getInstance("SHA-256").digest(data)

    fun keyId(key: ByteArray): Int = sha256("meshlearn key id".toByteArray() + key)[0].toInt() and 0xFF

    fun keyName(key: ByteArray): String = sha256("meshlearn key name".toByteArray() + key).take(4).joinToString("") { "%02x".format(it.toInt() and 0xFF) }

    private fun nonce(kid: Int, msgId: Long): ByteArray = ByteBuffer.allocate(5).put(kid.toByte()).putInt(msgId.toInt()).array()

    private fun stream(enc: ByteArray, nonce: ByteArray, length: Int): ByteArray {
        val out = ByteArray(length)
        var i = 0
        while (i * 32 < length) {
            val block = prf(enc, nonce + ByteBuffer.allocate(4).putInt(i).array())
            for (j in 0 until minOf(32, length - i * 32)) out[i * 32 + j] = block[j]
            i++
        }
        return out
    }

    private fun xor(a: ByteArray, b: ByteArray) = ByteArray(a.size) { (a[it].toInt() xor b[it].toInt()).toByte() }

    fun seal(body: ByteArray, msgId: Long, key: ByteArray): ByteArray {
        val enc = prf(key, "meshlearn seal enc".toByteArray())
        val mac = prf(key, "meshlearn seal mac".toByteArray())
        val n = nonce(keyId(key), msgId)
        val ct = xor(body, stream(enc, n, body.size))
        return byteArrayOf(n[0]) + ct + prf(mac, n + ct).copyOf(TAG)
    }

    /** The compressed body and the key that opened it. Throws ProtocolError when no key fits. */
    fun unseal(data: ByteArray, msgId: Long, keys: (Int) -> List<ByteArray>): Pair<ByteArray, ByteArray> {
        if (data.size < 1 + TAG) throw ProtocolError("sealed message too short")
        val kid = data[0].toInt() and 0xFF
        val n = nonce(kid, msgId)
        val ct = data.copyOfRange(1, data.size - TAG)
        val tag = data.copyOfRange(data.size - TAG, data.size)
        for (key in keys(kid)) {
            val mac = prf(key, "meshlearn seal mac".toByteArray())
            if (MessageDigest.isEqual(prf(mac, n + ct).copyOf(TAG), tag)) {
                return xor(ct, stream(prf(key, "meshlearn seal enc".toByteArray()), n, ct.size)) to key
            }
        }
        throw ProtocolError("sealed with a key this radio does not have, or changed on the way")
    }
}

/** What the messenger asks about sealing (phoneseal.py, hubseal.py). */
interface Sealer {
    /** The key name and key to seal a new message to dest with, or null. */
    fun sendKey(dest: String): Pair<String, ByteArray>?
    fun keyNamed(name: String): ByteArray?
    fun openKeys(kid: Int): List<ByteArray>
    /** Whether to take a message from src (key = what sealed it, null = not sealed). */
    fun heard(src: String, key: ByteArray?): Boolean
}

/** A phone's school key, from its lessons (a port of phoneseal.py). The key before the newest is kept a while. */
class PhoneSeal(private val db: Db) : Sealer {
    @Volatile private var keys: List<Pair<String, ByteArray>> = emptyList()
    @Volatile var strict = false
        private set

    init {
        val data = db.one("SELECT value FROM settings WHERE key = 'seal'")?.str("value")?.let { runCatching { Json.parse(it).asMap() }.getOrNull() }
        keys = (data?.get("keys").asList() ?: emptyList()).mapNotNull { it.asMap() }.mapNotNull { k ->
            val hex = k["k"] as? String ?: return@mapNotNull null
            if (HEX_KEY.matches(hex)) (k["n"]?.toString() ?: "") to hexBytes(hex) else null
        }
        strict = db.one("SELECT value FROM settings WHERE key = 'seal_strict'")?.str("value") == "1"
    }

    fun sealed(): Boolean = keys.isNotEmpty()

    /** The school key from a course pack. Returns true if it is new. */
    fun import(bundle: Any?): Boolean {
        val hex = bundle.asMap()?.get("k") as? String ?: return false
        if (!HEX_KEY.matches(hex)) return false
        val key = hexBytes(hex)
        val name = Seal.keyName(key)
        if (keys.firstOrNull()?.first == name) return false
        keys = listOf(name to key) + keys.filter { it.first != name }.take(1)
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('seal', ?)",
            Json.dumps(mapOf("keys" to keys.map { mapOf("n" to it.first, "k" to it.second.joinToString("") { b -> "%02x".format(b.toInt() and 0xFF) }) })))
        return true
    }

    override fun sendKey(dest: String): Pair<String, ByteArray>? = keys.firstOrNull()
    override fun keyNamed(name: String): ByteArray? = keys.firstOrNull { it.first == name }?.second
    override fun openKeys(kid: Int): List<ByteArray> = keys.map { it.second }.filter { Seal.keyId(it) == kid }

    override fun heard(src: String, key: ByteArray?): Boolean {
        if (key != null) {
            if (!strict) {
                strict = true
                db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('seal_strict', '1')")
            }
            return true
        }
        return !strict
    }

    companion object {
        private val HEX_KEY = Regex("[0-9a-f]{${Seal.KEY_BYTES * 2}}")
        private fun hexBytes(hex: String) = ByteArray(hex.length / 2) { hex.substring(it * 2, it * 2 + 2).toInt(16).toByte() }
    }
}
