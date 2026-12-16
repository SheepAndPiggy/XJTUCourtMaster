/**
 * 通用UI工具函数
 * 提供toast、loading、表单验证等功能
 */

(function(window) {
  'use strict';

  const AppUI = {
    // Toast通知
    toast: function(message, type = 'info', duration = 3000) {
      const existingToast = document.querySelector('.app-toast');
      if (existingToast) {
        existingToast.remove();
      }

      const toast = document.createElement('div');
      toast.className = `app-toast ${type}`;
      toast.textContent = message;
      document.body.appendChild(toast);

      // 触发显示动画
      requestAnimationFrame(() => {
        toast.classList.add('show');
      });

      // 自动隐藏
      setTimeout(() => {
        toast.classList.remove('show');
        setTimeout(() => toast.remove(), 300);
      }, duration);

      return toast;
    },

    // 全局加载状态
    loading: {
      show: function(text = '处理中...') {
        let loader = document.getElementById('appLoading');
        if (!loader) {
          loader = document.createElement('div');
          loader.id = 'appLoading';
          loader.className = 'app-loading';
          loader.innerHTML = `
            <div>
              <div class="loading-spinner"></div>
              <div class="loading-text">${text}</div>
            </div>
          `;
          document.body.appendChild(loader);
        }
        loader.querySelector('.loading-text').textContent = text;
        loader.classList.add('active');
      },

      hide: function() {
        const loader = document.getElementById('appLoading');
        if (loader) {
          loader.classList.remove('active');
        }
      }
    },

    // 按钮加载状态
    buttonLoading: {
      start: function(button, loadingText) {
        if (!button) return;
        
        button.setAttribute('data-loading', 'true');
        button.disabled = true;
        
        const textSpan = button.querySelector('.btn-text');
        
        if (!textSpan) {
          const originalHTML = button.innerHTML;
          button.setAttribute('data-original-html', originalHTML);
          button.innerHTML = `
            <span class="btn-text">${originalHTML}</span>
            <span class="btn-spinner">
              <i class="bi bi-arrow-repeat spinning"></i>
            </span>
          `;
        }
        
        if (loadingText) {
          button.querySelector('.btn-text').textContent = loadingText;
        }
      },

      stop: function(button) {
        if (!button) return;
        
        button.setAttribute('data-loading', 'false');
        button.disabled = false;
        
        const originalHTML = button.getAttribute('data-original-html');
        if (originalHTML) {
          button.innerHTML = originalHTML;
          button.removeAttribute('data-original-html');
        }
      }
    },

    // 表单验证
    formValidation: {
      validateField: function(input, rules) {
        const value = input.value.trim();
        let isValid = true;
        let message = '';

        if (rules.required && !value) {
          isValid = false;
          message = '此字段为必填项';
        } else if (rules.minLength && value.length < rules.minLength) {
          isValid = false;
          message = `至少需要${rules.minLength}个字符`;
        } else if (rules.maxLength && value.length > rules.maxLength) {
          isValid = false;
          message = `不能超过${rules.maxLength}个字符`;
        } else if (rules.pattern && !rules.pattern.test(value)) {
          isValid = false;
          message = rules.patternMessage || '格式不正确';
        } else if (rules.custom && !rules.custom(value)) {
          isValid = false;
          message = rules.customMessage || '验证失败';
        }

        this.updateFieldUI(input, isValid, message);
        return isValid;
      },

      updateFieldUI: function(input, isValid, message) {
        input.classList.remove('is-valid', 'is-invalid');
        
        const feedbackEl = input.parentElement.querySelector('.invalid-feedback, .valid-feedback');
        if (feedbackEl) {
          feedbackEl.remove();
        }

        if (isValid && input.value.trim()) {
          input.classList.add('is-valid');
          const feedback = document.createElement('div');
          feedback.className = 'valid-feedback';
          feedback.textContent = '✓ 格式正确';
          input.parentElement.appendChild(feedback);
        } else if (!isValid) {
          input.classList.add('is-invalid');
          const feedback = document.createElement('div');
          feedback.className = 'invalid-feedback';
          feedback.textContent = message;
          input.parentElement.appendChild(feedback);
        }
      },

      clearFieldUI: function(input) {
        input.classList.remove('is-valid', 'is-invalid');
        const feedbackEl = input.parentElement.querySelector('.invalid-feedback, .valid-feedback');
        if (feedbackEl) {
          feedbackEl.remove();
        }
      }
    },

    // 折叠面板
    collapsible: {
      init: function(element) {
        if (!element) return;
        
        const header = element.querySelector('.form-collapsible-header');
        const body = element.querySelector('.form-collapsible-body');
        
        if (!header || !body) return;
        
        header.addEventListener('click', () => {
          const isOpen = element.classList.contains('open');
          
          if (isOpen) {
            element.classList.remove('open');
            body.style.maxHeight = '0';
          } else {
            element.classList.add('open');
            body.style.maxHeight = body.scrollHeight + 'px';
          }
        });
      },

      initAll: function() {
        document.querySelectorAll('.form-collapsible').forEach(el => {
          this.init(el);
        });
      }
    },

    // 确认对话框增强
    confirm: function(message, options = {}) {
      const defaults = {
        title: '确认操作',
        confirmText: '确定',
        cancelText: '取消',
        type: 'warning' // 'warning', 'danger', 'info'
      };
      
      const config = { ...defaults, ...options };
      
      // 简单实现，可以后续用更美观的模态框替换
      return window.confirm(`${config.title}\n\n${message}`);
    },

    // 工具函数
    utils: {
      debounce: function(func, wait) {
        let timeout;
        return function executedFunction(...args) {
          const later = () => {
            clearTimeout(timeout);
            func(...args);
          };
          clearTimeout(timeout);
          timeout = setTimeout(later, wait);
        };
      },

      throttle: function(func, limit) {
        let inThrottle;
        return function(...args) {
          if (!inThrottle) {
            func.apply(this, args);
            inThrottle = true;
            setTimeout(() => inThrottle = false, limit);
          }
        };
      },

      isMobile: function() {
        return window.innerWidth <= 768;
      },

      isTablet: function() {
        return window.innerWidth > 768 && window.innerWidth <= 992;
      },

      scrollToElement: function(element, offset = 0) {
        if (!element) return;
        
        const elementPosition = element.getBoundingClientRect().top;
        const offsetPosition = elementPosition + window.pageYOffset - offset;

        window.scrollTo({
          top: offsetPosition,
          behavior: 'smooth'
        });
      }
    }
  };

  // 页面加载完成后初始化
  document.addEventListener('DOMContentLoaded', function() {
    // 初始化所有折叠面板
    AppUI.collapsible.initAll();

    // 拦截所有表单提交，显示加载状态
    document.querySelectorAll('form').forEach(form => {
      form.addEventListener('submit', function(e) {
        const button = e.submitter;
        // Respect cancelled confirmations, AJAX handlers and named submitters.
        if (e.defaultPrevented || !button || button.name || form.method === 'dialog'
            || button.hasAttribute('data-no-loading') || !button.matches('button.btn')) return;
        window.setTimeout(() => {
          if (!e.defaultPrevented) AppUI.buttonLoading.start(button);
        }, 0);
      });
    });

    window.addEventListener('pageshow', () => {
      document.querySelectorAll('button[data-loading="true"]').forEach(AppUI.buttonLoading.stop);
    });

    // Only transient success messages become toasts. Keep errors and task details readable.
    const alerts = document.querySelectorAll('[data-flash].alert-success');
    if (alerts.length === 1) {
      AppUI.toast(alerts[0].textContent.trim(), 'success');
      alerts[0].hidden = true;
    }
  });

  // 暴露到全局
  window.AppUI = AppUI;

})(window);
