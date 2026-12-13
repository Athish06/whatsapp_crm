import React, { createContext, useState, useContext, useEffect } from 'react';
import { authAPI } from '../lib/api';

const AuthContext = createContext(null);

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within AuthProvider');
  }
  return context;
};

const clearStoredAuth = () => {
  sessionStorage.removeItem('auth_token');
  sessionStorage.removeItem('auth_user');
  sessionStorage.removeItem('isAuthenticated');
  // Also purge any legacy localStorage auth keys so closed tabs never stay logged in
  localStorage.removeItem('auth_token');
  localStorage.removeItem('auth_user');
  localStorage.removeItem('isAuthenticated');
};

const persistStoredAuth = (userData, accessToken = null) => {
  // Use sessionStorage so token survives page refresh in this tab,
  // but is automatically cleared when the tab is closed.
  if (accessToken) {
    sessionStorage.setItem('auth_token', accessToken);
  }
  if (userData) {
    sessionStorage.setItem('auth_user', JSON.stringify(userData));
  }
  sessionStorage.setItem('isAuthenticated', 'true');
  localStorage.removeItem('auth_token');
  localStorage.removeItem('auth_user');
  localStorage.removeItem('isAuthenticated');
};

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(() => {
    try {
      const saved = sessionStorage.getItem('auth_user');
      return saved ? JSON.parse(saved) : null;
    } catch {
      return null;
    }
  });
  const [loading, setLoading] = useState(true);
  const [isAuthenticated, setIsAuthenticated] = useState(false);

  // Initialize and verify auth state on page load / refresh
  useEffect(() => {
    const checkAuth = async () => {
      const hasTabSession =
        Boolean(sessionStorage.getItem('auth_token')) ||
        sessionStorage.getItem('isAuthenticated') === 'true';

      if (!hasTabSession) {
        // Tab was closed (or new tab opened): clear any lingering cookie/storage token
        clearStoredAuth();
        authAPI.logout().catch(() => {});
        setIsAuthenticated(false);
        setUser(null);
        setLoading(false);
        return;
      }

      try {
        const res = await authAPI.me();
        const meUser = { user_id: res.data?.user_id, email: res.data?.email };
        persistStoredAuth(meUser);
        setUser(meUser);
        setIsAuthenticated(true);
      } catch (error) {
        const statusCode = error?.response?.status;
        if (statusCode === 401 || statusCode === 403) {
          clearStoredAuth();
          setIsAuthenticated(false);
          setUser(null);
        } else {
          // Transient network/server restart during refresh: keep existing tab session
          setIsAuthenticated(true);
        }
      } finally {
        setLoading(false);
      }
    };

    checkAuth();
  }, []);

  /**
   * Login user with email and password.
   * Stores JWT in HTTP-only cookie and persists Bearer fallback in localStorage.
   */
  const login = async (email, password) => {
    try {
      const response = await authAPI.login(email, password);
      const { access_token } = response.data;
      const userObj = { email };

      persistStoredAuth(userObj, access_token);
      setUser(userObj);
      setIsAuthenticated(true);

      return response.data;
    } catch (error) {
      clearStoredAuth();
      setIsAuthenticated(false);
      setUser(null);
      throw error;
    }
  };

  /**
   * Register new user.
   */
  const register = async (email, password, full_name) => {
    try {
      const response = await authAPI.register(email, password, full_name);
      const { access_token } = response.data;
      const userObj = { email, full_name };

      persistStoredAuth(userObj, access_token);
      setUser(userObj);
      setIsAuthenticated(true);

      return response.data;
    } catch (error) {
      clearStoredAuth();
      setIsAuthenticated(false);
      setUser(null);
      throw error;
    }
  };

  /**
   * Logout user and clear all auth tokens/cookies.
   */
  const logout = async () => {
    try {
      await authAPI.logout();
    } catch (error) {
      console.error('Logout error:', error);
    } finally {
      clearStoredAuth();
      setUser(null);
      setIsAuthenticated(false);
    }
  };

  return (
    <AuthContext.Provider 
      value={{ 
        user, 
        loading, 
        isAuthenticated,
        token: isAuthenticated, // For backward compatibility
        login, 
        register, 
        logout 
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};
