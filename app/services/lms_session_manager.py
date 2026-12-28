# app/services/lms_session_manager.py
import os
import json
import pickle
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Dict, Optional, Any, Tuple
import logging
from app.models.account import account_manager
from app.models.lms_models import LMSCredentials

# Configure logging
logger = logging.getLogger(__name__)

class LMSSessionManager:
    """
    Manages LMS session cookies with secure storage and automatic cleanup.
    Handles session persistence, expiration, and cleanup operations.
    """

    # Short-TTL process-local cache to avoid repeated Firestore reads for the same account
    # across concurrent or sequential requests within a single Cloud Run instance.
    # Keyed by (session_data_path, account_id) so isolated test paths never collide.
    _mem_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
    _mem_cache_lock = threading.Lock()
    _MEM_CACHE_TTL_SECONDS = 60.0
    _persist_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lms-sess-save")
    _persist_gen_lock = threading.Lock()
    _persist_gen: Dict[str, int] = {}

    @classmethod
    def _bump_persist_gen(cls, account_id: str) -> int:
        with cls._persist_gen_lock:
            gen = cls._persist_gen.get(account_id, 0) + 1
            cls._persist_gen[account_id] = gen
            return gen

    @classmethod
    def _is_current_persist_gen(cls, account_id: str, gen: int) -> bool:
        with cls._persist_gen_lock:
            return cls._persist_gen.get(account_id, 0) == gen

    def __init__(self):
        self.session_timeout = timedelta(hours=2)  # Default session timeout
        self.cleanup_interval = timedelta(hours=24)  # Cleanup old sessions daily
        self.max_session_age = timedelta(days=7)  # Maximum age for session files

    def _cache_key(self, account_id: str) -> Tuple[str, str]:
        return (self._get_session_data_path(account_id), account_id)

    def _get_mem_cached(self, account_id: str) -> Optional[Dict[str, Any]]:
        key = self._cache_key(account_id)
        with self._mem_cache_lock:
            entry = self._mem_cache.get(key)
            if not entry:
                return None
            cached_at, data = entry
            if (time.monotonic() - cached_at) >= self._MEM_CACHE_TTL_SECONDS:
                self._mem_cache.pop(key, None)
                return None
            return dict(data)

    def _set_mem_cached(self, account_id: str, session_data: Dict[str, Any]) -> None:
        key = self._cache_key(account_id)
        with self._mem_cache_lock:
            self._mem_cache[key] = (time.monotonic(), dict(session_data))

    def _evict_mem_cached(self, account_id: str) -> None:
        key = self._cache_key(account_id)
        with self._mem_cache_lock:
            self._mem_cache.pop(key, None)

    def touch_lms_session_memory(self, account_id: str, ttl_minutes: int = 25) -> None:
        """Slide LMS expiry in process memory only (0 Firestore writes) after a verified live LMS hit."""
        key = self._cache_key(account_id)
        now = datetime.now()
        new_lms_exp = now + timedelta(minutes=ttl_minutes)
        with self._mem_cache_lock:
            entry = self._mem_cache.get(key)
            if not entry:
                return
            _, data = entry
            updated = dict(data)
            updated['last_accessed'] = now.isoformat()
            if updated.get('lms_cookies'):
                updated['lms_expires_at'] = new_lms_exp.isoformat()
                try:
                    cur_exp = datetime.fromisoformat(updated['expires_at'])
                    if new_lms_exp > cur_exp:
                        updated['expires_at'] = new_lms_exp.isoformat()
                except (ValueError, TypeError, KeyError):
                    pass
            self._mem_cache[key] = (time.monotonic(), updated)
    
    def store_session_cookies(self, account_id: str, cookies: Dict[str, str], 
                            expires_at: Optional[datetime] = None, 
                            session_type: str = 'combined') -> bool:
        """
        Store session cookies securely for an account.
        Supports both CMS and LMS cookies in a unified storage.
        
        Args:
            account_id: Account ID
            cookies: Session cookies dictionary
            expires_at: Session expiration time (defaults to now + session_timeout)
            session_type: Type of session ('cms', 'lms', or 'combined')
            
        Returns:
            True if storage successful, False otherwise
        """
        try:
            if expires_at is None:
                expires_at = datetime.now() + self.session_timeout
            
            logger.debug(f"Storing {session_type} session cookies for account {account_id}")
            
            # Get account data path for LMS sessions
            session_data_path = self._get_session_data_path(account_id)
            os.makedirs(os.path.dirname(session_data_path), exist_ok=True)
            
            # Only load existing session data when merging partial cookie types ('cms' or 'lms').
            # A 'combined' write replaces the full bundle, so skip the pre-read Firestore round-trip.
            existing_data = None
            if session_type != 'combined':
                existing_data = self._load_raw_session_data(account_id)
            
            now = datetime.now()
            cms_cookies, lms_cookies = self._split_session_cookies(cookies)

            # Prepare session data
            if existing_data and session_type != 'combined':
                # Merge with existing cookies without letting CMS saves extend stale LMS expiry
                session_data = existing_data.copy()

                if session_type == 'cms':
                    session_data['cms_cookies'] = cms_cookies
                    prev_lms_cookies = existing_data.get('lms_cookies') or {}
                    prev_lms_exp = self._get_lms_expiry(existing_data)
                    if prev_lms_cookies and prev_lms_exp and now <= prev_lms_exp:
                        session_data['lms_cookies'] = prev_lms_cookies
                        session_data['lms_expires_at'] = prev_lms_exp.isoformat()
                    else:
                        session_data['lms_cookies'] = {}
                        session_data.pop('lms_expires_at', None)

                elif session_type == 'lms':
                    session_data['lms_cookies'] = lms_cookies
                    if 'cms_cookies' not in session_data:
                        session_data['cms_cookies'] = {}
                    if lms_cookies:
                        session_data['lms_expires_at'] = expires_at.isoformat()
                    else:
                        session_data.pop('lms_expires_at', None)

                all_cookies = {}
                all_cookies.update(session_data.get('cms_cookies', {}))
                all_cookies.update(session_data.get('lms_cookies', {}))
                session_data['cookies'] = all_cookies

            else:
                # Create new session data
                session_data = {
                    'account_id': account_id,
                    'cookies': cookies,
                    'created_at': now.isoformat(),
                    'expires_at': expires_at.isoformat(),
                    'last_accessed': now.isoformat(),
                    'session_type': session_type,
                    'cms_cookies': cms_cookies,
                    'lms_cookies': lms_cookies,
                }
                if lms_cookies and session_type in ('lms', 'combined'):
                    session_data['lms_expires_at'] = expires_at.isoformat()

            # Update timestamps
            session_data['expires_at'] = expires_at.isoformat()
            session_data['last_accessed'] = now.isoformat()
            
            # Store session data securely
            try:
                with open(session_data_path, 'wb') as f:
                    pickle.dump(session_data, f)
                # Set file permissions (read/write for owner only)
                os.chmod(session_data_path, 0o600)
            except OSError as cache_err:
                logger.debug(f"Skipped local session file write for account {account_id}: {cache_err}")
            
            self._set_mem_cached(account_id, session_data)
            gen = self._bump_persist_gen(account_id)
            if os.environ.get('PYTEST_CURRENT_TEST') or os.environ.get('SYNC_SESSION_PERSIST', 'false').lower() == 'true':
                self._save_to_firestore(account_id, session_data)
            else:
                snapshot = dict(session_data)

                def _persist_if_current(acct=account_id, snap=snapshot, expected_gen=gen):
                    if self._is_current_persist_gen(acct, expected_gen):
                        self._save_to_firestore(acct, snap)

                try:
                    self._persist_executor.submit(_persist_if_current)
                except Exception:
                    _persist_if_current()
            
            logger.info(f"Successfully stored {len(cookies)} {session_type} session cookies for account {account_id}")
            return True
            
        except Exception as e:
            logger.error(f"Error storing session cookies for account {account_id}: {e}")
            return False
    
    def load_session_cookies(self, account_id: str, cookie_type: str = 'all') -> Optional[Dict[str, str]]:
        """
        Load session cookies for an account.
        
        Args:
            account_id: Account ID
            cookie_type: Type of cookies to load ('all', 'cms', 'lms')
            
        Returns:
            Session cookies dictionary or None if not available/expired
        """
        try:
            session_data = self._load_raw_session_data(account_id)
            if not session_data:
                logger.debug(f"No session data found for account {account_id}")
                return None
            
            # Check if session has expired
            expires_at = datetime.fromisoformat(session_data['expires_at'])
            if datetime.now() > expires_at:
                logger.debug(f"Session expired for account {account_id}")
                self._cleanup_session_file(account_id)
                return None
            
            # Return requested cookie type (pure read: no disk or Firestore writes on read)
            if cookie_type == 'cms':
                cookies = session_data.get('cms_cookies', {})
            elif cookie_type == 'lms':
                cookies = session_data.get('lms_cookies', {})
            else:  # 'all' or any other value
                cookies = session_data.get('cookies', {})
            
            logger.debug(f"Successfully loaded {len(cookies)} {cookie_type} session cookies for account {account_id}")
            return cookies
            
        except Exception as e:
            logger.error(f"Error loading session cookies for account {account_id}: {e}")
            # Clean up corrupted session file
            self._cleanup_session_file(account_id)
            return None
    
    def get_cms_cookies(self, account_id: str) -> Optional[Dict[str, str]]:
        """
        Get CMS-specific cookies for an account.
        
        Args:
            account_id: Account ID
            
        Returns:
            CMS cookies dictionary or None if not available
        """
        return self.load_session_cookies(account_id, 'cms')
    
    def get_lms_cookies(self, account_id: str) -> Optional[Dict[str, str]]:
        """
        Get LMS-specific cookies for an account.
        
        Args:
            account_id: Account ID
            
        Returns:
            LMS cookies dictionary or None if not available
        """
        return self.load_session_cookies(account_id, 'lms')
    
    def is_session_valid(self, account_id: str) -> bool:
        """
        Check if session is valid (exists and not expired).
        
        Args:
            account_id: Account ID
            
        Returns:
            True if session is valid, False otherwise
        """
        try:
            session_data = self._load_raw_session_data(account_id)
            if not session_data:
                return False
            
            # Check expiration
            expires_at = datetime.fromisoformat(session_data['expires_at'])
            return datetime.now() <= expires_at
            
        except Exception as e:
            logger.error(f"Error checking session validity for account {account_id}: {e}")
            return False

    def _split_session_cookies(self, cookies: Dict[str, str]):
        """Split a flat cookie dictionary into CMS and LMS cookie dicts."""
        cms_cookies = {
            k: v for k, v in cookies.items()
            if any(domain in k.lower() for domain in ['cms', 'bahria'])
            or k.lower() in ['asp.net_sessionid', 'viewstate', '__viewstate']
        }
        lms_cookies = {
            k: v for k, v in cookies.items()
            if any(domain in k.lower() for domain in ['lms'])
            or k.lower() in ['phpsessid', 'lms_session']
        }
        return cms_cookies, lms_cookies

    def _get_lms_expiry(self, session_data: Dict[str, Any]) -> Optional[datetime]:
        """Return LMS cookie expiry independently of CMS expiry."""
        try:
            lms_exp = session_data.get('lms_expires_at')
            if lms_exp:
                return datetime.fromisoformat(lms_exp)
            # Legacy records before lms_expires_at: cap trust window at 25m from creation
            # so a later CMS save cannot silently extend an old PHPSESSID.
            created_at = datetime.fromisoformat(session_data['created_at'])
            expires_at = datetime.fromisoformat(session_data['expires_at'])
            return min(expires_at, created_at + timedelta(minutes=25))
        except (ValueError, TypeError, KeyError):
            return None

    def _load_raw_session_data(self, account_id: str, bypass_mem_cache: bool = False) -> Optional[Dict[str, Any]]:
        """Load raw session data from memory cache, Firestore, or local pickle cache."""
        if not bypass_mem_cache:
            cached = self._get_mem_cached(account_id)
            if cached is not None:
                if self._validate_session_data(cached):
                    return cached
                self._evict_mem_cached(account_id)

        session_data = self._load_from_firestore(account_id)
        session_data_path = self._get_session_data_path(account_id)
        if not session_data:
            if not os.path.exists(session_data_path):
                return None
            with open(session_data_path, 'rb') as f:
                session_data = pickle.load(f)
        if not self._validate_session_data(session_data):
            return None
        self._set_mem_cached(account_id, session_data)
        return dict(session_data)

    def load_session_bundle(
        self,
        account_id: str,
        require_phpsessid: bool = True,
        expiring_threshold_seconds: int = 300,
    ) -> Optional[Dict[str, Any]]:
        """Single-lookup helper returning LMS cookies, expiry, and expiring-soon flag."""
        try:
            session_data = self._load_raw_session_data(account_id)
            if not session_data:
                return None

            now = datetime.now()
            expires_at = datetime.fromisoformat(session_data['expires_at'])
            if now > expires_at:
                return None

            lms_cookies = session_data.get('lms_cookies') or {}
            if not lms_cookies:
                return None

            if require_phpsessid:
                has_php = any(k.lower() == 'phpsessid' and v for k, v in lms_cookies.items())
                if not has_php:
                    return None

            lms_expires_at = self._get_lms_expiry(session_data)
            if not lms_expires_at or now > lms_expires_at:
                return None

            lms_time_remaining = (lms_expires_at - now).total_seconds()
            all_cookies = session_data.get('cookies') or dict(lms_cookies)
            return {
                'cookies': all_cookies,
                'lms_cookies': lms_cookies,
                'lms_expires_at': lms_expires_at,
                'lms_time_remaining': lms_time_remaining,
                'expiring_soon': 0 < lms_time_remaining <= expiring_threshold_seconds,
            }
        except Exception as e:
            logger.error(f"Error loading session bundle for account {account_id}: {e}")
            return None

    def is_lms_session_valid(self, account_id: str, require_phpsessid: bool = True) -> bool:
        """Check whether stored LMS cookies (e.g. PHPSESSID) exist and are not expired."""
        try:
            session_data = self._load_raw_session_data(account_id)
            if not session_data:
                return False

            lms_cookies = session_data.get('lms_cookies') or {}
            if not lms_cookies:
                return False

            if require_phpsessid:
                has_php = any(k.lower() == 'phpsessid' and v for k, v in lms_cookies.items())
                if not has_php:
                    return False

            lms_expires_at = self._get_lms_expiry(session_data)
            if not lms_expires_at:
                return False
            return datetime.now() <= lms_expires_at
        except Exception as e:
            logger.error(f"Error checking LMS session validity for account {account_id}: {e}")
            return False
    
    def refresh_session_with_backoff(self, account_id: str, max_retries: int = 3, 
                                     auth_callback: Optional[callable] = None) -> bool:
        """
        Refresh session with exponential backoff retry logic.
        
        This method clears the existing session and optionally triggers re-authentication
        through a callback function. The callback should handle the actual authentication
        process (CMS login + gateway access).
        
        Args:
            account_id: Account ID
            max_retries: Maximum number of retry attempts
            auth_callback: Optional callback function to perform authentication.
                          Should accept account_id and return True on success.
            
        Returns:
            True if refresh successful, False otherwise
        """
        base_delay = 1.0
        last_error = None
        
        for attempt in range(max_retries):
            try:
                logger.debug(f"Attempting session refresh for account {account_id} (attempt {attempt + 1}/{max_retries})")
                
                # Clear existing session
                self.clear_session(account_id)
                logger.debug(f"Cleared existing session for account {account_id}")
                
                # If auth callback provided, use it to re-authenticate
                if auth_callback:
                    try:
                        logger.debug(f"Invoking authentication callback for account {account_id}")
                        if auth_callback(account_id):
                            logger.info(f"Session refresh successful for account {account_id} on attempt {attempt + 1}")
                            return True
                        else:
                            last_error = "Authentication callback returned False"
                            logger.warning(f"Authentication callback failed for account {account_id}")
                    except Exception as auth_error:
                        last_error = f"Authentication callback error: {auth_error}"
                        logger.warning(f"Authentication callback raised exception for account {account_id}: {auth_error}")
                        raise
                else:
                    # No callback provided, just clear session and return success
                    logger.info(f"Session cleared for refresh on account {account_id} (no auth callback)")
                    return True
                
            except Exception as e:
                last_error = str(e)
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    logger.warning(f"Session refresh attempt {attempt + 1} failed for account {account_id}: {e}, retrying in {delay}s")
                    import time
                    time.sleep(delay)
                else:
                    logger.error(f"Session refresh failed after {max_retries} attempts for account {account_id}. Last error: {last_error}")
                    return False
        
        logger.error(f"Session refresh failed after {max_retries} attempts for account {account_id}. Last error: {last_error}")
        return False
    
    def extend_session(self, account_id: str, additional_time: Optional[timedelta] = None) -> bool:
        """
        Extend session expiration time.
        
        Args:
            account_id: Account ID
            additional_time: Additional time to add (defaults to session_timeout)
            
        Returns:
            True if extension successful, False otherwise
        """
        try:
            if additional_time is None:
                additional_time = self.session_timeout
            
            session_data = self._load_raw_session_data(account_id)
            session_data_path = self._get_session_data_path(account_id)
            if not session_data:
                logger.debug(f"No session to extend for account {account_id}")
                return False
            
            # Extend expiration time
            current_expires = datetime.fromisoformat(session_data['expires_at'])
            new_expires = max(datetime.now(), current_expires) + additional_time
            
            session_data['expires_at'] = new_expires.isoformat()
            session_data['last_accessed'] = datetime.now().isoformat()
            
            # Save updated session data
            try:
                os.makedirs(os.path.dirname(session_data_path), exist_ok=True)
                with open(session_data_path, 'wb') as f:
                    pickle.dump(session_data, f)
            except OSError as cache_err:
                logger.debug(f"Skipped local session cache write during extend for account {account_id}: {cache_err}")
            self._save_to_firestore(account_id, session_data)
            self._set_mem_cached(account_id, session_data)
            
            logger.debug(f"Extended session for account {account_id} until {new_expires}")
            return True
            
        except Exception as e:
            logger.error(f"Error extending session for account {account_id}: {e}")
            return False
    
    def clear_session(self, account_id: str) -> bool:
        """
        Clear session data for an account.
        
        Args:
            account_id: Account ID
            
        Returns:
            True if clearing successful, False otherwise
        """
        try:
            logger.info(f"Clearing session for account {account_id}")
            self._bump_persist_gen(account_id)
            return self._cleanup_session_file(account_id)
            
        except Exception as e:
            logger.error(f"Error clearing session for account {account_id}: {e}")
            return False
    
    def cleanup_expired_sessions(self) -> Dict[str, int]:
        """
        Clean up expired sessions across all accounts.
        
        Returns:
            Dictionary with cleanup statistics
        """
        cleanup_stats = {
            'checked': 0,
            'expired': 0,
            'corrupted': 0,
            'errors': 0
        }
        
        try:
            logger.info("Starting cleanup of expired sessions")
            
            # Get accounts directory
            accounts_dir = account_manager.accounts_dir
            
            if not os.path.exists(accounts_dir):
                logger.debug("No accounts directory found")
                return cleanup_stats
            
            # Iterate through account directories
            for account_id in os.listdir(accounts_dir):
                account_dir = os.path.join(accounts_dir, account_id)
                
                if not os.path.isdir(account_dir):
                    continue
                
                try:
                    session_file = self._get_session_data_path(account_id)
                    
                    if not os.path.exists(session_file):
                        continue
                    
                    cleanup_stats['checked'] += 1
                    
                    # Check if session is expired or corrupted
                    try:
                        with open(session_file, 'rb') as f:
                            session_data = pickle.load(f)
                        
                        if not self._validate_session_data(session_data):
                            logger.debug(f"Removing corrupted session for account {account_id}")
                            os.remove(session_file)
                            cleanup_stats['corrupted'] += 1
                            continue
                        
                        # Check expiration
                        expires_at = datetime.fromisoformat(session_data['expires_at'])
                        if datetime.now() > expires_at:
                            logger.debug(f"Removing expired session for account {account_id}")
                            os.remove(session_file)
                            cleanup_stats['expired'] += 1
                        
                    except (pickle.PickleError, ValueError, KeyError) as e:
                        logger.debug(f"Removing corrupted session file for account {account_id}: {e}")
                        os.remove(session_file)
                        cleanup_stats['corrupted'] += 1
                    
                except Exception as e:
                    logger.warning(f"Error processing session for account {account_id}: {e}")
                    cleanup_stats['errors'] += 1
            
            logger.info(f"Session cleanup completed: {cleanup_stats}")
            return cleanup_stats
            
        except Exception as e:
            logger.error(f"Error during session cleanup: {e}")
            cleanup_stats['errors'] += 1
            return cleanup_stats
    
    def get_session_info(self, account_id: str) -> Optional[Dict[str, Any]]:
        """
        Get session information for an account.
        
        Args:
            account_id: Account ID
            
        Returns:
            Session information dictionary or None if no session
        """
        try:
            session_data = self._load_raw_session_data(account_id)
            if not session_data:
                return None
            
            expires_at = datetime.fromisoformat(session_data['expires_at'])
            created_at = datetime.fromisoformat(session_data['created_at'])
            last_accessed = datetime.fromisoformat(session_data['last_accessed'])
            
            # Calculate time remaining
            now = datetime.now()
            time_remaining = (expires_at - now).total_seconds() if expires_at > now else 0
            
            # Determine session health status
            if time_remaining <= 0:
                status = 'expired'
            elif time_remaining < 300:  # Less than 5 minutes
                status = 'expiring_soon'
            elif time_remaining < 1800:  # Less than 30 minutes
                status = 'active_low'
            else:
                status = 'active'
            
            lms_expires_at = self._get_lms_expiry(session_data)
            lms_time_remaining = (
                (lms_expires_at - now).total_seconds()
                if lms_expires_at and lms_expires_at > now
                else 0
            )

            return {
                'account_id': session_data['account_id'],
                'created_at': created_at,
                'expires_at': expires_at,
                'lms_expires_at': lms_expires_at,
                'last_accessed': last_accessed,
                'is_valid': time_remaining > 0,
                'time_remaining': time_remaining,
                'lms_time_remaining': lms_time_remaining,
                'cookie_count': len(session_data.get('cookies', {})),
                'cms_cookie_count': len(session_data.get('cms_cookies', {})),
                'lms_cookie_count': len(session_data.get('lms_cookies', {})),
                'status': status,
                'session_type': session_data.get('session_type', 'combined')
            }
            
        except Exception as e:
            logger.error(f"Error getting session info for account {account_id}: {e}", exc_info=True)
            return None
    
    def is_session_expiring_soon(self, account_id: str, threshold_seconds: int = 300,
                                 cookie_type: str = 'all') -> bool:
        """
        Check if session is expiring soon (within threshold).
        
        Args:
            account_id: Account ID
            threshold_seconds: Time threshold in seconds (default 5 minutes)
            cookie_type: 'all' (overall expiry) or 'lms' (LMS cookie expiry)
            
        Returns:
            True if session is expiring soon, False otherwise
        """
        try:
            session_info = self.get_session_info(account_id)
            if not session_info:
                return False

            remaining_key = 'lms_time_remaining' if cookie_type == 'lms' else 'time_remaining'
            return 0 < session_info[remaining_key] <= threshold_seconds
            
        except Exception as e:
            logger.error(f"Error checking session expiry for account {account_id}: {e}")
            return False
    
    def _get_session_data_path(self, account_id: str) -> str:
        """
        Get the file path for storing session data.
        
        Args:
            account_id: Account ID
            
        Returns:
            File path for session data
        """
        account_dir = account_manager.get_account_directory(account_id)
        lms_dir = os.path.join(account_dir, 'lms')
        return os.path.join(lms_dir, 'session_data.pkl')
    
    def _validate_session_data(self, session_data: Any) -> bool:
        """
        Validate session data structure.
        Supports both old and new session data formats.
        
        Args:
            session_data: Session data to validate
            
        Returns:
            True if valid, False otherwise
        """
        try:
            if not isinstance(session_data, dict):
                return False
            
            required_fields = ['account_id', 'created_at', 'expires_at']
            for field in required_fields:
                if field not in session_data:
                    return False
            
            # Validate datetime fields
            datetime.fromisoformat(session_data['created_at'])
            datetime.fromisoformat(session_data['expires_at'])
            
            # Validate cookies - support both old and new formats
            has_cookies = False
            
            # Check for old format (just 'cookies')
            if 'cookies' in session_data and isinstance(session_data['cookies'], dict):
                has_cookies = True
            
            # Check for new format (separate cms_cookies and lms_cookies)
            if ('cms_cookies' in session_data and isinstance(session_data['cms_cookies'], dict)) or \
               ('lms_cookies' in session_data and isinstance(session_data['lms_cookies'], dict)):
                has_cookies = True
            
            if not has_cookies:
                return False
            
            return True
            
        except (ValueError, TypeError, KeyError):
            return False
    
    def _cleanup_session_file(self, account_id: str) -> bool:
        """
        Remove session file for an account.
        
        Args:
            account_id: Account ID
            
        Returns:
            True if cleanup successful, False otherwise
        """
        try:
            self._evict_mem_cached(account_id)
            self._delete_from_firestore(account_id)
            
            session_data_path = self._get_session_data_path(account_id)
            
            if os.path.exists(session_data_path):
                os.remove(session_data_path)
                logger.debug(f"Removed session file for account {account_id}")
            
            return True
            
        except Exception as e:
            logger.error(f"Error removing session file for account {account_id}: {e}")
            return False

    def _save_to_firestore(self, account_id: str, session_data: dict) -> bool:
        """Save session data to Firestore"""
        try:
            from app.services.firestore_service import get_firestore_service
            fs = get_firestore_service()
            if fs.is_available():
                from app.utils.session_encryption import encrypt_session
                doc_id = f'{account_id}_lms_session'
                if not fs.save_document('account_data', doc_id, encrypt_session(doc_id, session_data)):
                    return False
                logger.debug(f"Saved LMS session to Firestore for account {account_id}")
                return True
        except Exception as e:
            logger.warning(f"Failed to save LMS session to Firestore for account {account_id}: {e}")
        return False

    def _load_from_firestore(self, account_id: str) -> Optional[dict]:
        """Load session data from Firestore"""
        try:
            from app.services.firestore_service import get_firestore_service
            fs = get_firestore_service()
            if fs.is_available():
                from app.utils.session_encryption import decrypt_session
                doc_id = f'{account_id}_lms_session'
                data = decrypt_session(doc_id, fs.get_document('account_data', doc_id))
                if data:
                    logger.debug(f"Loaded LMS session from Firestore for account {account_id}")
                    return data
        except Exception as e:
            logger.warning(f"Failed to load LMS session from Firestore for account {account_id}: {e}")
        return None

    def _delete_from_firestore(self, account_id: str) -> bool:
        """Delete session data from Firestore"""
        try:
            from app.services.firestore_service import get_firestore_service
            fs = get_firestore_service()
            if fs.is_available():
                fs.delete_document('account_data', f'{account_id}_lms_session')
                logger.debug(f"Deleted LMS session from Firestore for account {account_id}")
                return True
        except Exception as e:
            logger.warning(f"Failed to delete LMS session from Firestore for account {account_id}: {e}")
        return False