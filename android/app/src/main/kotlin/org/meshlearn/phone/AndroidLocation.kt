package org.meshlearn.phone

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import org.meshlearn.core.GeoFix
import org.meshlearn.core.LocationSource

/** The phone's GPS for the range test (RangeTest.kt). Listens only while a test runs, as GPS drains the battery. */
class AndroidLocation(private val context: Context) : LocationSource, LocationListener {
    private val lm = context.getSystemService(Context.LOCATION_SERVICE) as LocationManager
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var last: GeoFix? = null

    private fun granted() = context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED

    private fun gpsOn() = runCatching { lm.isProviderEnabled(LocationManager.GPS_PROVIDER) }.getOrDefault(false)

    override fun start() {
        last = null   // a test starts from a fresh fix, never one remembered from an earlier walk
        main.post {
            if (!granted()) return@post
            try {
                lm.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1000L, 0f, this, Looper.getMainLooper())
            } catch (_: SecurityException) {
            } catch (_: IllegalArgumentException) {   // a phone with no GPS
            }
        }
    }

    override fun stop() {
        main.post { runCatching { lm.removeUpdates(this) } }
    }

    override fun current(): GeoFix? = last

    override fun problem(): String = when {
        !granted() -> "MeshLearn may not use this phone's location. Go back, open Range test again, and allow it."
        !gpsOn() -> "Location is turned off on this phone. Turn it on in the quick settings."
        last == null -> "Waiting for a GPS fix. Outdoors, with a view of the sky, this takes up to a minute."
        else -> ""
    }

    override fun onLocationChanged(location: Location) {
        last = GeoFix(location.latitude, location.longitude, location.accuracy.toDouble(), System.currentTimeMillis())
    }

    // Android 9 and older call these; newer versions have defaults.
    @Deprecated("Android 9 and older")
    override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) {}
    override fun onProviderEnabled(provider: String) {}
    override fun onProviderDisabled(provider: String) {}
}
